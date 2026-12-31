"""Does a note still hold? A newer note of the same project may say otherwise.

Agents act on an outdated value even when the current one is also in front of
them, and a briefing usually shows only the old note. So the conflict is
resolved before anyone reads it: a local model compares each note with the
closest newer notes of its project and, where one changes something, the note
carries the correction from then on: what no longer holds, what holds now,
since when, and which note says so (``context["outdated"]``). Briefings, search
results, ``memory_get`` and the gateway show it next to the note.

Two questions, because one is not enough: asked to find a conflict, a small
model finds one (22 of 60 were real). So each claim is put to it again on its
own, with both texts, and only a confirmed one is written. A different model
(``MEMEE_CURRENCY_CONFIRM_BASE_URL``, ``_MODEL``) is the better second opinion:
it refused 17 of 69 claims the first had confirmed itself. Nothing is hidden,
rewritten or re-ranked; retiring a decision is ``engine/supersede``.

A note is looked at once, then again only when it is edited or a newer
neighbour appears (``context["currency"]``). The half-hourly
``learn --drain --until-empty`` and the nightly dream run a capped pass
(``MEMEE_CURRENCY_MAX_PER_RUN``, 100; 0 = off); ``memee currency`` runs it by
hand.

``call_llm`` is the monkeypatch seam for tests.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import update
from sqlalchemy.orm import Session

logger = logging.getLogger("memee.currency")

MIN_COS = 0.60
MAX_NEWER = 4
EXCERPT_CHARS = 900
SAY_CHARS = 160
MAX_FAILURES = 5

_SYSTEM = (
    "You get OLD, a note from a project's memory, and NEWER notes from the same "
    "project. Would an agent that acts on OLD today be misled, because a NEWER "
    "note says that something OLD states is no longer so (changed, finished, "
    "abandoned, fixed)? An addition, a next step or a different topic is \"no\". "
    'When unsure answer "no".\n'
    'Reply with JSON only: {"outdated": "yes" | "no", "by": <number of the NEWER '
    'note>, "old_says": "<the part of OLD that no longer holds>", "new_says": '
    '"<what holds now>"}. Write old_says and new_says in the language of OLD, '
    "each under 20 words."
)

_CONFIRM = (
    "OLD and NEW are two notes from one project. A reviewer claims that NEW makes "
    "part of OLD untrue. Check the claim against both texts. \"right\" = OLD really "
    "states the claimed thing as current AND NEW really says it is now different. "
    "\"wrong\" = OLD does not state that, or NEW only adds something, or they are "
    "about different things, or OLD is a dated record of a past event that is still "
    'true as history.\nReply with JSON only: {"why": "<10 words>", "claim": "right" | "wrong"}'
)


def call_llm(messages: list[dict], *, endpoint=None, timeout: float | None = None,
             think: bool = False) -> str:
    from memee.engine import session_llm

    return session_llm.call_llm(messages, endpoint=endpoint, timeout=timeout, think=think)


def outdated(memory) -> dict | None:
    """``{"by", "since", "said", "now"}`` when a newer note changed this one."""
    ctx = getattr(memory, "context", None)
    mark = ctx.get("outdated") if isinstance(ctx, dict) else None
    return mark if isinstance(mark, dict) and mark.get("now") and mark.get("by") else None


def warning(memory) -> str:
    """One line for a reader of the note, or ``""``. It quotes the newer note
    and leaves the conclusion to the reader: a verdict can be wrong."""
    mark = outdated(memory)
    if not mark:
        return ""
    return (f"⚠ a newer note (mem:{str(mark['by'])[:8]}, {mark.get('since') or '?'}) "
            f"says: {mark['now']}")


def _source_hash(m) -> str:
    return hashlib.sha256(f"{m.title}\0{m.content}".encode()).hexdigest()[:16]


def _notes(session: Session) -> list:
    from memee.engine.supersede import out_of_circulation
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.staging import active_memories

    rows = active_brain(active_memories(session.query(Memory))).filter(
        Memory.deprecated_at.is_(None), Memory.created_at.isnot(None))
    return [m for m in rows if not out_of_circulation(m)]


def candidates(session: Session, limit: int = 0) -> list[tuple]:
    """``(note, [newer neighbours])`` not compared yet, newest notes first."""
    import numpy as np

    from memee.engine.supersede import _same_project, _vector

    rows = [(m, _vector(m)) for m in _notes(session) if m.projects]
    dim = max((len(v) for _, v in rows if v is not None), default=0)
    rows = [(m, v) for m, v in rows if v is not None and len(v) == dim]
    if len(rows) < 2:
        return []
    rows.sort(key=lambda r: r[0].created_at)
    mat = np.stack([v for _, v in rows])
    out = []
    for i in range(len(rows) - 2, -1, -1):
        old = rows[i][0]
        sims = mat[i + 1:] @ mat[i]
        newer = []
        for j in np.argsort(-sims):
            if sims[j] < MIN_COS or len(newer) >= MAX_NEWER:
                break
            m = rows[i + 1 + int(j)][0]
            if m.created_at > old.created_at and _same_project(old, m):
                newer.append(m)
        seen = (old.context or {}).get("currency") or {}
        same_text = seen.get("text") == _source_hash(old)
        if newer and not (same_text and {m.id[:8] for m in newer} <= set(seen.get("with") or [])):
            out.append((old, newer))
            if limit and len(out) >= limit:
                break
    return out


def _show(m) -> str:
    from memee.redaction import redact_secrets

    text = " ".join((m.content or "").split())[:EXCERPT_CHARS]
    return redact_secrets(f"({m.created_at:%Y-%m-%d}, {m.type}) {m.title}: {text}")


def confirmer():
    """The second model's endpoint, or ``None``."""
    from memee.config import settings
    from memee.engine.llm_extract import Endpoint, resolve_api_key

    url, model = settings.currency_confirm_base_url, settings.currency_confirm_model
    if not url or not model:
        return None
    return Endpoint(url, model, resolve_api_key(settings.currency_confirm_api_key, url))


def _confirm(messages: list[dict], *, endpoint=None, timeout: float | None = None) -> str:
    second = confirmer()
    if second is not None:
        try:
            return call_llm(messages, endpoint=second, timeout=min(timeout or 60, 60))
        except Exception as exc:
            logger.info("currency: second model failed: %s", exc)
    return call_llm(messages, endpoint=endpoint, timeout=timeout)


def judge(old: str, newer: list[str], *, endpoint=None, timeout: float | None = None) -> dict | None:
    """``parse``'s verdict on the rendered notes, its claim confirmed."""
    from memee.engine.llm_extract import extract_json

    body = "\n\n".join([f"OLD {old}"] + [f"NEWER {i} {t}" for i, t in enumerate(newer, 1)])
    got = parse(call_llm([{"role": "system", "content": _SYSTEM},
                          {"role": "user", "content": body}],
                         endpoint=endpoint, timeout=timeout), len(newer))
    if not got:
        return got
    raw = extract_json(_confirm([
        {"role": "system", "content": _CONFIRM},
        {"role": "user", "content": f"OLD {old}\n\nNEW {newer[got['by']]}\n\nCLAIM: no longer "
                                    f"holds: {got['said']} / holds now: {got['now']}"},
    ], endpoint=endpoint, timeout=timeout) or "")
    right = isinstance(raw, dict) and str(raw.get("claim")).strip().lower() == "right"
    return got if right else {}


def parse(reply: str, count: int) -> dict | None:
    """``{}`` = still holds, ``{"by": index, "said", "now"}`` = outdated,
    ``None`` = no usable answer."""
    from memee.engine.llm_extract import extract_json

    raw = extract_json(reply or "")
    if not isinstance(raw, dict):
        return None
    verdict = str(raw.get("outdated")).strip().lower()
    if verdict in ("no", "false"):
        return {}
    said, now = (" ".join(str(raw.get(k) or "").split())[:SAY_CHARS]
                 for k in ("old_says", "new_says"))
    try:
        by = int(raw.get("by"))
    except (TypeError, ValueError):
        return None
    if verdict not in ("yes", "true") or not 1 <= by <= count or not said or not now:
        return None
    return {"by": by - 1, "said": said, "now": now}


def _write(session: Session, memory_id: str, **changes) -> None:
    """A plain UPDATE: a verdict is not an edit of the note."""
    from memee.storage.models import Memory

    ctx = session.query(Memory.context).filter(Memory.id == memory_id).scalar()
    ctx = {**(ctx if isinstance(ctx, dict) else {}), **changes}
    session.execute(
        update(Memory).where(Memory.id == memory_id)
        .values(context={k: v for k, v in ctx.items() if v is not None},
                updated_at=Memory.updated_at)
        .execution_options(synchronize_session=False))


def drop_dead_marks(session: Session) -> int:
    """A correction whose source left circulation no longer counts; the note is
    compared again."""
    rows = _notes(session)
    alive = {m.id for m in rows}
    dead = [m.id for m in rows if (mark := outdated(m)) and mark["by"] not in alive]
    for mid in dead:
        _write(session, mid, outdated=None, currency=None)
    if dead:
        session.commit()
        session.expire_all()
    return len(dead)


def check(session: Session, *, apply: bool = False, limit: int = 0, endpoint=None,
          timeout: float | None = None, workers: int = 3, max_seconds: float = 0,
          progress=None) -> dict:
    """Compare notes with their newer neighbours. Commits note by note."""
    from memee.redaction import redact_secrets

    if apply:
        drop_dead_marks(session)
    rows = candidates(session, limit)
    # Built here: ORM rows stay in one thread.
    asks = [(old.id, old.title, _source_hash(old),
             [(m.id, m.title, f"{m.created_at:%Y-%m-%d}") for m in newer],
             (_show(old), [_show(m) for m in newer])) for old, newer in rows]
    report = {"candidates": len(asks), "checked": 0, "outdated": 0, "failed": 0, "rows": []}
    started = time.monotonic()
    failures = [0]  # in a row; a server that went away ends the run

    def ask(item):
        if failures[0] >= MAX_FAILURES or (
                max_seconds and time.monotonic() - started >= max_seconds):
            return "late"
        try:
            got = judge(*item[4], endpoint=endpoint, timeout=timeout)
            failures[0] = 0
            return got
        except Exception as exc:
            failures[0] += 1
            logger.info("currency: %s failed: %s", item[0][:8], exc)
            return "failed"

    with ThreadPoolExecutor(max(1, workers)) as pool:
        for (mid, title, digest, newer, _), got in zip(asks, pool.map(ask, asks)):
            if got == "late":
                continue
            if got == "failed":
                report["failed"] += 1
                continue
            report["checked"] += 1
            mark = None
            if got:
                by, by_title, since = newer[got["by"]]
                mark = {"by": by, "since": since, "said": redact_secrets(got["said"]),
                        "now": redact_secrets(got["now"])}
                report["outdated"] += 1
                report["rows"].append({"id": mid[:8], "title": title,
                                       "by_title": by_title, **mark})
            if apply:
                _write(session, mid, outdated=mark, currency={
                    "text": digest, "with": [i[:8] for i, *_ in newer]})
                session.commit()
            if progress is not None:
                progress(report)
    session.expire_all()
    return report


def dream_pass(session: Session, *, max_seconds: float = 900) -> int:
    """Unattended: up to ``MEMEE_CURRENCY_MAX_PER_RUN`` notes on a live endpoint."""
    from memee.engine.scope_label import live_endpoint

    try:
        cap = max(0, int(os.environ.get("MEMEE_CURRENCY_MAX_PER_RUN", "100")))
    except ValueError:
        cap = 100
    if not cap or not candidates(session, 1):
        return 0
    ep = live_endpoint()
    if ep is None:
        return 0
    return check(session, apply=True, limit=cap, endpoint=ep,
                 max_seconds=max_seconds)["outdated"]
