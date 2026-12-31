"""One short gloss per memory in the user's other language.

A question asked in one language misses a note written in another: BM25 shares
no words with it and a small embedding model ranks same-language notes first.
Translating every question would add seconds to each one, so the note carries
the translation instead: a short gloss in ``Memory.summary``, which the
full-text index already covers, and a vector that is the mean of the note and
its gloss. Every client benefits (MCP, hooks, gateway) and nothing is computed
at question time.

Off unless ``MEMEE_SEARCH_LANGUAGES`` names at least two languages, e.g.
``"Czech, English"``. The gloss is search material, never shown as the note's
own text; ``context["gloss"]`` holds the hash of the text it was made from, so
an edited note gets a new one. The half-hourly
``learn --drain --until-empty`` and the nightly dream run a capped pass
(``MEMEE_GLOSS_MAX_PER_RUN``, 200); ``memee gloss`` runs it by hand.

``call_llm`` is the monkeypatch seam for tests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import update
from sqlalchemy.orm import Session

logger = logging.getLogger("memee.gloss")

BATCH = 4
EXCERPT_CHARS = 500
MAX_GLOSS_CHARS = 400
#: Share of a gloss's words found in the note above which it is no translation.
SAME_LANGUAGE = 0.55

_SYSTEM = (
    "You translate notes from a personal knowledge base so they can be found "
    "in another language. The user works in: {langs}. For each note first name "
    "the language it is written in (judge by the sentences, not by product "
    "names or English technical terms), then pick a DIFFERENT language from "
    "the list and write the gloss in that one: the title translated, then one "
    "short sentence with the concrete claim. At most 35 words in all. Use the "
    "everyday words a person would type when asking. Keep product, project and "
    "file names as they are. Add nothing the note does not say.\n"
    'Reply with JSON only: {{"glosses": [{{"id": "<id>", "written_in": '
    '"<language>", "gloss_in": "<another language>", "text": "<gloss>"}}]}}'
)


def languages() -> list[str]:
    raw = os.environ.get("MEMEE_SEARCH_LANGUAGES", "")
    return [x.strip() for x in raw.split(",") if x.strip()]


def enabled() -> bool:
    return len(languages()) >= 2


def call_llm(messages: list[dict], *, endpoint=None, timeout: float | None = None) -> str:
    from memee.engine import session_llm

    return session_llm.call_llm(messages, endpoint=endpoint, timeout=timeout, think=False)


def own_summary(memory) -> str:
    """The note's own summary: ``""`` when the field holds only a gloss."""
    ctx = getattr(memory, "context", None)
    if isinstance(ctx, dict) and ctx.get("gloss"):
        return ""
    return (getattr(memory, "summary", "") or "").strip()


def _source_hash(m) -> str:
    raw = f"{','.join(languages())}\0{m.title}\0{m.content}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def candidates(session: Session, limit: int = 0) -> list:
    """Active notes with no gloss, or one made from an older text. Newest first.

    A ``summary`` somebody else wrote (a pack, an import) is left alone.
    """
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.staging import active_memories

    q = active_brain(active_memories(session.query(Memory))).filter(
        Memory.deprecated_at.is_(None)
    ).order_by(Memory.created_at.desc())
    out = []
    for m in q:
        made_from = (m.context or {}).get("gloss") if isinstance(m.context, dict) else None
        if made_from == _source_hash(m) or (m.summary and not made_from):
            continue
        out.append(m)
        if limit and len(out) >= limit:
            break
    return out


def _note(m) -> dict:
    from memee.redaction import redact_secrets

    return {
        "id": m.id[:8], "title": redact_secrets(m.title or ""),
        "text": redact_secrets(" ".join((m.content or "").split())[:EXCERPT_CHARS]),
    }


def build_messages(notes: list[dict], target: str = "") -> list[dict]:
    system = _SYSTEM.format(langs=", ".join(languages()))
    if target:
        system += f"\nThese notes are NOT in {target}: write every gloss in {target}."
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(notes, ensure_ascii=False, indent=1)},
    ]


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"\w+", text.lower()) if len(w) > 2}


def _untranslated(gloss: str, note: dict) -> bool:
    """A real translation shares little but names with its source."""
    words = _words(gloss)
    return bool(words) and (
        len(words & _words(f"{note['title']} {note['text']}")) / len(words) > SAME_LANGUAGE
    )


def parse(reply: str, notes: list[dict]) -> dict[str, tuple[str, str]]:
    """``{short id: (gloss, language it claims)}`` for ids that were asked."""
    from memee.engine.llm_extract import extract_json

    raw = extract_json(reply or "")
    if isinstance(raw, dict):
        raw = raw.get("glosses")
    asked = {n["id"] for n in notes}
    out: dict[str, tuple[str, str]] = {}
    for it in raw if isinstance(raw, list) else []:
        if not isinstance(it, dict):
            continue
        mid = str(it.get("id") or "").strip()[:8]
        text = " ".join(str(it.get("text") or "").split())
        if mid in asked and len(text) >= 10:
            out[mid] = (text[:MAX_GLOSS_CHARS], str(it.get("gloss_in") or "").strip())
    return out


def translate(notes: list[dict], *, endpoint=None, timeout: float | None = None) -> dict:
    """``{short id: gloss}``. A gloss that came back in the note's own language
    is asked for once more with the target named, then given up on."""
    got = parse(call_llm(build_messages(notes), endpoint=endpoint, timeout=timeout), notes)
    out, again = {}, {}
    for n in notes:
        text, claimed = got.get(n["id"], ("", ""))
        if text and not _untranslated(text, n):
            out[n["id"]] = text
        elif text:
            others = [x for x in languages() if x.lower() != claimed.lower()]
            again.setdefault(others[0], []).append(n)
    for target, rest in again.items():
        reply = call_llm(build_messages(rest, target), endpoint=endpoint, timeout=timeout)
        for mid, (text, _) in parse(reply, rest).items():
            if not _untranslated(text, next(n for n in rest if n["id"] == mid)):
                out[mid] = text
    return out


def write_glosses(
    session: Session, *, apply: bool = False, limit: int = 0, endpoint=None,
    timeout: float | None = None, workers: int = 3, max_seconds: float = 0,
    progress=None,
) -> dict:
    """Write missing glosses. Commits per batch; the note's own text, its
    history and ``updated_at`` stay as they are."""
    from memee.engine.embeddings import embed_memory_text
    from memee.redaction import redact_secrets
    from memee.storage.models import Memory, fresh_context

    report = {"candidates": 0, "written": 0, "failed_batches": 0, "rows": []}
    if not enabled():
        return report
    rows = candidates(session, limit)
    report["candidates"] = len(rows)
    batches = [rows[i:i + BATCH] for i in range(0, len(rows), BATCH)]
    # Everything the workers need is built here: ORM rows stay in one thread.
    asks = [
        [(m.id, _note(m), _source_hash(m),
          (m.title or "", m.content or "", m.tags)) for m in b]
        for b in batches
    ]
    started = time.monotonic()

    def ask(batch):
        if max_seconds and time.monotonic() - started >= max_seconds:
            return None
        try:
            return translate([n for _, n, *_ in batch], endpoint=endpoint,
                             timeout=timeout)
        except Exception as exc:
            logger.info("gloss: batch failed: %s", exc)
            return "failed"

    with ThreadPoolExecutor(max(1, workers)) as pool:
        for batch, got in zip(asks, pool.map(ask, asks)):
            if got is None:
                continue
            if got == "failed":
                report["failed_batches"] += 1
                continue
            for mid, note, digest, fields in batch:
                gloss = redact_secrets(got.get(note["id"], ""))
                if not gloss:
                    # No usable answer twice: leave it until the note changes.
                    if apply:
                        session.execute(
                            update(Memory).where(Memory.id == mid)
                            .values(context={**fresh_context(session, mid), "gloss": digest},
                                    updated_at=Memory.updated_at)
                            .execution_options(synchronize_session=False)
                        )
                    continue
                report["written"] += 1
                report["rows"].append(
                    {"id": note["id"], "title": note["title"][:90], "gloss": gloss})
                if apply:
                    # A plain UPDATE: a gloss is not an edit of the note.
                    vec = embed_memory_text(*fields, gloss=gloss)
                    session.execute(
                        update(Memory).where(Memory.id == mid)
                        .values(summary=gloss,
                                context={**fresh_context(session, mid), "gloss": digest},
                                updated_at=Memory.updated_at,
                                **({"embedding": vec} if vec else {}))
                        .execution_options(synchronize_session=False)
                    )
            if apply:
                session.commit()
            if progress is not None:
                progress(report)
    session.expire_all()
    return report


def dream_pass(session: Session, *, max_seconds: float = 900) -> int:
    """Nightly: up to ``MEMEE_GLOSS_MAX_PER_RUN`` notes on a live endpoint."""
    from memee.engine.scope_label import live_endpoint

    try:
        cap = max(0, int(os.environ.get("MEMEE_GLOSS_MAX_PER_RUN", "200")))
    except ValueError:
        cap = 200
    if not enabled() or not cap or not candidates(session, 1):
        return 0
    ep = live_endpoint()
    if ep is None:
        return 0
    return write_glosses(session, apply=True, limit=cap, endpoint=ep,
                         max_seconds=max_seconds)["written"]
