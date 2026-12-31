"""LLM-judged usage — did the session actually use what it was shown?

The finding this module answers
-------------------------------

Memee learns which memories help mainly from agents citing them inline
(``[mem:xxxxxxxx]``) or from somebody running ``memee validate``. Measured on
a live brain over 30 days: ~1,500 routed bullets shown, 4 citations. Agents do
not cite, nobody validates, so nothing matures and nothing bad is falsified.

The session-LLM worker (``engine/session_llm.py``) already reads every
finished session with a local model. This module adds a second question to
that pass, asked only when the session was shown memories at all:

    for each memory shown to this session — was it ``used``, ``contradicted``
    or ``ignored``, and which verbatim passage of the transcript shows it?

Trust but verify
----------------

The model's answer is a claim, not evidence. A verdict is accepted only when

* its id is one of the memories this session was really shown (briefing
  bullets / ranking snapshots of the session's briefing events, the top of
  its ``memory_search`` results, ``memory_get`` / ``get_briefing`` results in
  the transcript) — anything else is dropped as ``not_shown``;
* its quote, whitespace-normalised and case-folded, occurs in the session
  digest the model was given (which is transcript text only; the memory list
  is a separate section, so quoting the memory back to itself proves
  nothing and is dropped as ``quote_not_found``);
* the quote is long enough to mean something (``MIN_QUOTE_CHARS``);
* the model did not give the same memory two different non-ignored verdicts
  (``conflicting`` — doubt defaults to ``ignored``).

Malformed JSON is "no verdicts", never an error.

Where an accepted verdict goes
------------------------------

``used``:
  * audit ``usage_judged`` (signed by :data:`JUDGE_ACTOR`, never the memory's
    own provenance), once per memory per session — a member of
    ``USAGE_CREDIT_ACTIONS``, so every "already credited?" guard sees it, and
    a *proven* kind in ``memee adoption``;
  * usage credit (``outcome.credit_usage``: application_count, hypothesis →
    tested) only when nothing else credited the memory in this session, and
    at most ``MEMEE_OUTCOME_MAX_PER_SESSION`` memories per session — so the
    count of credits per session is unchanged by this path;
  * fractional behavioural support (``behavioral.record_support``, source
    ``judged_use``) under every existing guard: once per memory/project/day,
    the daily cap, the implicit cap relative to explicit evidence, no support
    for contested memories, the ``validated`` ceiling, explicit evidence for
    canon. Full weight when the session is also *corroborated* (a non-fix
    commit landed / tests passed — ``behavioral.session_corroborated``);
    otherwise :func:`uncorroborated_factor` of it (default 0.5; 0 restores
    "corroborated sessions only"). Corroboration is evidence the work held
    up; the judge is evidence the memory was acted on, and in professions
    that never commit code or run tests it is the only evidence there will
    ever be, so it earns support — at half the weight.

``contradicted``:
  * fractional behavioural β (``behavioral.record_contra``, source
    ``judged_contra``) — capped in total, can demote a rung, can never
    deprecate on its own. No usage credit.

Idempotence: an audit ``session_judged`` row (``memory_id`` NULL) marks the
session; a second pass over it applies nothing.

Kill switch: ``MEMEE_SESSION_LLM_JUDGE=0``. ``MEMEE_USAGE_LEARNING=0`` and
``MEMEE_BEHAVIORAL_EVIDENCE=0`` keep applying to their halves.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

ENABLED_ENV = "MEMEE_SESSION_LLM_JUDGE"
UNCORROBORATED_ENV = "MEMEE_JUDGE_UNCORROBORATED_FACTOR"
JUDGE_ACTOR = "session-llm-judge"

VERDICT_USED = "used"
VERDICT_CONTRADICTED = "contradicted"
VERDICT_IGNORED = "ignored"
_VERDICTS = (VERDICT_USED, VERDICT_CONTRADICTED, VERDICT_IGNORED)

#: Most memories put in front of the judge per session (prompt size).
MAX_SHOWN = 15
#: Top-N results of each ``memory_search`` in the session count as shown.
SEARCH_TOP = 3
#: Memory excerpt length in the judge prompt.
EXCERPT_CHARS = 240
#: Session digest budget for the judge prompt.
DIGEST_MAX_CHARS = 10_000
#: One turn's share of the digest.
TURN_CHARS = 700
#: A quote shorter than this (normalised) is too generic to verify anything.
MIN_QUOTE_CHARS = 12
#: Shared informative terms for a turn to count as "about" a shown memory.
MIN_TURN_OVERLAP = 2
DEFAULT_UNCORROBORATED_FACTOR = 0.5


def judge_enabled() -> bool:
    """On by default; ``MEMEE_SESSION_LLM_JUDGE=0/off/false/no`` disables."""
    return os.environ.get(ENABLED_ENV, "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def uncorroborated_factor() -> float:
    """Share of the support weight an uncorroborated session's judged use
    earns. ``[0, 1]``; ``0`` means judged use needs corroboration."""
    raw = os.environ.get(UNCORROBORATED_ENV, "").strip()
    if not raw:
        return DEFAULT_UNCORROBORATED_FACTOR
    try:
        v = float(raw)
    except ValueError:
        return DEFAULT_UNCORROBORATED_FACTOR
    if v != v:  # NaN
        return DEFAULT_UNCORROBORATED_FACTOR
    return max(0.0, min(1.0, v))


# ── What the session was shown ────────────────────────────────────────────


@dataclass(frozen=True)
class ShownMemory:
    """Plain-data view of one shown memory (safe to pass to a worker thread)."""

    id: str
    short: str
    title: str
    excerpt: str
    tags: tuple = ()
    via: str = ""  # "briefing:L1" | "search" | "memory_get" | "get_briefing"


def _excerpt(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", (text or "")).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def shown_memories(
    session: Session, session_id: str, transcript_path: str = "",
) -> list[ShownMemory]:
    """Every active, readable memory this session was shown, in first-shown
    order, capped at :data:`MAX_SHOWN`. ``[]`` without a session id. Never
    raises (a read failure loses signal, not the drain)."""
    from memee.engine.citations import short_hash
    from memee.engine.outcome import _is_always_shown
    from memee.engine.telemetry import BRIEFING_MARKER
    from memee.redaction import redact_secrets
    from memee.storage.brains import active_brain
    from memee.storage.models import (
        BriefingBullet,
        Memory,
        SearchEvent,
        SearchRankingSnapshot,
    )
    from memee.storage.staging import active_memories

    sid = (session_id or "").strip()[:255]
    if not sid:
        return []
    order: dict[str, str] = {}  # memory_id -> via, insertion = first shown

    def add(mid, via):
        if mid and mid not in order:
            order[mid] = via

    try:
        events = (
            session.query(SearchEvent.id, SearchEvent.ranker_version)
            .filter(SearchEvent.session_id == sid)
            .order_by(SearchEvent.created_at.asc())
            .limit(500)
            .all()
        )
        brief_ids = [eid for eid, rv in events if rv == BRIEFING_MARKER]
        search_ids = [eid for eid, rv in events if rv != BRIEFING_MARKER]
        bullets: dict[str, list] = {}
        if brief_ids:
            for eid, mid, layer, rank in (
                session.query(
                    BriefingBullet.event_id, BriefingBullet.memory_id,
                    BriefingBullet.layer, BriefingBullet.rank,
                )
                .filter(
                    BriefingBullet.event_id.in_(brief_ids),
                    BriefingBullet.memory_id.isnot(None),
                )
                .all()
            ):
                bullets.setdefault(eid, []).append((rank or 0, mid, layer))
            # Briefing events written before the bullet ledger existed have
            # only ranking snapshots (the routed layer).
            legacy = [e for e in brief_ids if e not in bullets]
            if legacy:
                for eid, mid, rank in (
                    session.query(
                        SearchRankingSnapshot.event_id,
                        SearchRankingSnapshot.memory_id,
                        SearchRankingSnapshot.rank,
                    )
                    .filter(SearchRankingSnapshot.event_id.in_(legacy))
                    .all()
                ):
                    bullets.setdefault(eid, []).append((rank or 0, mid, "L1"))
        snaps: dict[str, list] = {}
        if search_ids:
            for eid, mid, rank in (
                session.query(
                    SearchRankingSnapshot.event_id,
                    SearchRankingSnapshot.memory_id,
                    SearchRankingSnapshot.rank,
                )
                .filter(
                    SearchRankingSnapshot.event_id.in_(search_ids),
                    SearchRankingSnapshot.rank < SEARCH_TOP,
                )
                .all()
            ):
                snaps.setdefault(eid, []).append((rank or 0, mid))
        for eid, rv in events:
            if rv == BRIEFING_MARKER:
                for _r, mid, layer in sorted(bullets.get(eid, [])):
                    add(mid, f"briefing:{layer}")
            else:
                for _r, mid in sorted(snaps.get(eid, [])):
                    add(mid, "search")
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("usage_judge: shown-memory read failed: %s", exc)

    if transcript_path:
        try:
            from memee.engine.transcript import (
                _memories_shown_via_tools,
                parse_tool_events,
            )

            tool_events = parse_tool_events(transcript_path)
            if tool_events:
                via_tools = _memories_shown_via_tools(session, tool_events)
                for mid, (_h, _t, idx) in sorted(
                    via_tools.items(), key=lambda kv: kv[1][2]
                ):
                    add(mid, "transcript")
        except Exception as exc:  # pragma: no cover
            logger.debug("usage_judge: transcript tool scan failed: %s", exc)

    if not order:
        return []
    try:
        rows = active_brain(
            active_memories(session.query(Memory).filter(Memory.id.in_(list(order))))
        ).all()
    except Exception as exc:  # pragma: no cover
        logger.debug("usage_judge: memory load failed: %s", exc)
        return []
    by_id = {m.id: m for m in rows}
    out: list[ShownMemory] = []
    for mid, via in order.items():
        mem = by_id.get(mid)
        if mem is None or mem.deprecated_at is not None:
            continue
        # A critical anti-pattern rides along with every briefing whatever the
        # task; "the agent avoided it" is not something a transcript shows.
        if _is_always_shown(mem):
            continue
        out.append(ShownMemory(
            id=mem.id,
            short=short_hash(mem.id),
            title=redact_secrets(_excerpt(mem.title or "", 200)),
            excerpt=redact_secrets(_excerpt(mem.content or "", EXCERPT_CHARS)),
            tags=tuple(str(t) for t in (mem.tags or [])[:8]),
            via=via,
        ))
        if len(out) >= MAX_SHOWN:
            break
    return out


# ── The session digest the judge reads ────────────────────────────────────


def _terms(text: str) -> set[str]:
    from memee.engine.behavioral import _terms as terms

    return terms(text)


def _window(text: str, needles: set[str], limit: int) -> str:
    """``text`` cut to ``limit`` chars around the first informative needle."""
    text = text.strip()
    if len(text) <= limit:
        return text
    low = text.lower()
    pos = min((p for p in (low.find(n) for n in needles) if p >= 0), default=0)
    start = max(0, pos - limit // 4)
    piece = text[start:start + limit]
    return ("…" if start else "") + piece + ("…" if start + limit < len(text) else "")


def build_digest(turns, shown: list[ShownMemory]) -> str:
    """Transcript passages where the shown memories could have been applied.

    Kept: turns sharing >= :data:`MIN_TURN_OVERLAP` informative terms with a
    shown memory (title, tags, excerpt), correction-like user turns with the
    assistant turn they answer, the first user turn (the task) and the final
    assistant turn (the outcome). Chronological, redacted, capped at
    :data:`DIGEST_MAX_CHARS` — the passages with most overlap win the budget.
    Language-agnostic: overlap is plain vocabulary, the correction markers are
    the transcript miner's own multilingual set.
    """
    from memee.engine.transcript import _CORRECTION, _PROHIBITION
    from memee.redaction import redact_secrets

    if not turns:
        return ""
    mem_terms = [
        _terms(f"{m.title} {' '.join(m.tags)} {m.excerpt}") for m in shown
    ]
    all_terms = set().union(*mem_terms) if mem_terms else set()

    picked: dict[int, float] = {}  # turn position -> priority

    def pick(i: int, prio: float) -> None:
        if 0 <= i < len(turns):
            picked[i] = max(picked.get(i, 0.0), prio)

    first_user = next((i for i, t in enumerate(turns) if t.role == "user"), None)
    if first_user is not None:
        pick(first_user, 100.0)
    last_asst = next(
        (i for i in range(len(turns) - 1, -1, -1) if turns[i].role == "assistant"),
        None,
    )
    if last_asst is not None:
        pick(last_asst, 90.0)
    for i, turn in enumerate(turns):
        tt = _terms(turn.text)
        best = max((len(tt & mt) for mt in mem_terms), default=0)
        if best >= MIN_TURN_OVERLAP:
            pick(i, float(best))
        if turn.role == "user" and i > 0:
            head = turn.text[:200]
            if _CORRECTION.search(head) or _PROHIBITION.search(head):
                pick(i, 50.0)
                pick(i - 1, 49.0)

    budget = DIGEST_MAX_CHARS
    chosen: list[int] = []
    for i, _prio in sorted(picked.items(), key=lambda kv: (-kv[1], kv[0])):
        cost = min(len(turns[i].text), TURN_CHARS) + 20
        if cost > budget:
            continue
        chosen.append(i)
        budget -= cost
    parts = []
    for i in sorted(chosen):
        t = turns[i]
        who = "User" if t.role == "user" else "Assistant"
        body = redact_secrets(_window(t.text, all_terms & _terms(t.text), TURN_CHARS))
        parts.append(f"{who}: {body}")
    return "\n\n".join(parts)


# ── Prompt + reply ────────────────────────────────────────────────────────

_SYSTEM = (
    "You audit ONE finished session between a human and an AI agent. Before "
    "or during the session the agent was shown some stored memories: notes "
    "from earlier work. The human may work in any profession and write in "
    "any language.\n\n"
    "For EACH memory listed, decide what the SESSION shows:\n"
    '- "used": the agent\'s actions or statements followed this memory '
    "(applied the advice, relied on the fact, deliberately avoided the "
    "mistake it describes).\n"
    '- "contradicted": the session showed the memory to be wrong or '
    "outdated: following it failed, or the human corrected the agent after "
    "it applied the memory.\n"
    '- "ignored": everything else, including a memory that merely shares a '
    "topic with the session. When in doubt, answer \"ignored\" — most "
    "memories in most sessions are ignored.\n\n"
    'Every "used" or "contradicted" verdict needs "quote": a short passage '
    "(roughly 5 to 30 words) copied character for character from the "
    "SESSION section, never from the memory text, in its original language, "
    "that shows the verdict. A verdict whose quote cannot be found in the "
    "session is discarded.\n\n"
    "Respond ONLY with one JSON object, no prose, no markdown fences:\n"
    '{"verdicts": [{"id": "<the 8-character id>", '
    '"verdict": "used|contradicted|ignored", "quote": "<verbatim passage>"}]}'
)


def build_messages(digest: str, shown: list[ShownMemory]) -> list[dict]:
    lines = []
    for m in shown:
        tags = f" (tags: {', '.join(m.tags)})" if m.tags else ""
        lines.append(f"[{m.short}] {m.title}{tags}\n    {m.excerpt}")
    user = (
        "MEMORIES SHOWN TO THIS SESSION:\n\n" + "\n".join(lines)
        + "\n\nSESSION (condensed to the relevant passages):\n\n" + digest
        + "\n\nGive one verdict per memory id."
    )
    return [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": user},
    ]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().casefold()


_QUOTE_TRIM = " \t\r\n\"'“”„‚‘’«»…."


@dataclass
class JudgeResult:
    accepted: list[dict] = field(default_factory=list)  # {id, short, title, verdict, quote}
    dropped: dict = field(default_factory=dict)          # reason -> count
    ignored: int = 0

    def as_dict(self) -> dict:
        return {
            "accepted": list(self.accepted),
            "dropped": dict(self.dropped),
            "ignored": self.ignored,
        }


def parse_verdicts(reply: str, shown: list[ShownMemory], digest: str) -> JudgeResult:
    """Validate the model's verdicts. Never raises; garbage → no verdicts."""
    from memee.engine.llm_extract import extract_json

    res = JudgeResult()

    def drop(reason: str) -> None:
        res.dropped[reason] = res.dropped.get(reason, 0) + 1

    raw = extract_json(reply or "")
    items = raw.get("verdicts") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        if (reply or "").strip():
            drop("malformed")
        return res

    by_short = {m.short.lower(): m for m in shown}
    haystack = _norm(digest)
    seen: dict[str, dict] = {}
    conflicted: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            drop("malformed")
            continue
        verdict = str(it.get("verdict") or "").strip().lower()
        if verdict not in _VERDICTS or verdict == VERDICT_IGNORED:
            res.ignored += 1
            continue
        key = str(it.get("id") or "").strip().strip("[]").lower()
        if key.startswith("mem:"):
            key = key[4:]
        mem = by_short.get(key)
        if mem is None:
            drop("not_shown")
            continue
        quote = _norm(str(it.get("quote") or "")).strip(_QUOTE_TRIM)
        if len(quote) < MIN_QUOTE_CHARS:
            drop("quote_too_short")
            continue
        if quote not in haystack:
            drop("quote_not_found")
            continue
        prev = seen.get(mem.id)
        if prev is not None:
            if prev["verdict"] != verdict:
                conflicted.add(mem.id)
            continue
        seen[mem.id] = {
            "id": mem.id, "short": mem.short, "title": mem.title,
            "verdict": verdict, "quote": str(it.get("quote") or "").strip()[:300],
        }
    for mid in conflicted:
        seen.pop(mid, None)
        drop("conflicting")
    res.accepted = list(seen.values())
    return res


# ── Applying accepted verdicts ────────────────────────────────────────────


def already_judged(session: Session, session_id: str) -> bool:
    from memee.storage.audit import ACTION_SESSION_JUDGED
    from memee.storage.models import AuditEvent

    sid = (session_id or "").strip()[:255]
    if not sid:
        return False
    try:
        return (
            session.query(AuditEvent.id)
            .filter(
                AuditEvent.action == ACTION_SESSION_JUDGED,
                AuditEvent.actor_session == sid,
            )
            .first()
            is not None
        )
    except Exception:
        return True  # cannot tell → do not risk crediting twice


def apply_verdicts(
    session: Session,
    result: JudgeResult,
    *,
    session_id: str,
    project: str = "",
    now: datetime | None = None,
) -> dict:
    """Book accepted verdicts (see the module docstring). Adds rows to
    ``session``; the caller commits. A database error propagates, so the
    caller can roll back the half-applied job instead of committing it."""
    receipt = {"used": 0, "contradicted": 0, "credited": 0,
               "support": 0, "contra": 0, "skipped": ""}
    sid = (session_id or "").strip()[:255]
    if not sid:
        receipt["skipped"] = "no_session_id"
        return receipt
    if not judge_enabled():
        receipt["skipped"] = "disabled"
        return receipt
    try:
        from memee.engine import behavioral
        from memee.engine.outcome import credit_usage, max_per_session
        from memee.engine.telemetry import _usage_learning_enabled
        from memee.storage.audit import (
            ACTION_SESSION_JUDGED,
            ACTION_USAGE_JUDGED,
            USAGE_CREDIT_ACTIONS,
            log_event,
            memories_with_action,
        )
        from memee.storage.brains import active_brain
        from memee.storage.models import Memory
        from memee.storage.staging import active_memories

        if already_judged(session, sid):
            receipt["skipped"] = "already_judged"
            return receipt
        now = now or datetime.now(timezone.utc)
        ids = [v["id"] for v in result.accepted]
        rows = {}
        if ids:
            rows = {
                m.id: m for m in active_brain(active_memories(
                    session.query(Memory).filter(Memory.id.in_(ids))
                )).all()
            }
        usage_on = _usage_learning_enabled()
        credited_before = memories_with_action(
            session, USAGE_CREDIT_ACTIONS, actor_session=sid,
        ) if ids else set()
        judged_before = memories_with_action(
            session, (ACTION_USAGE_JUDGED,), actor_session=sid,
        ) if ids else set()
        corroborated = behavioral.session_corroborated(session, sid)
        factor = 1.0 if corroborated else uncorroborated_factor()
        pkey = behavioral.project_key(session, project) if ids else ""
        cap = max_per_session()

        for v in result.accepted:
            mem = rows.get(v["id"])
            if mem is None or mem.deprecated_at is not None:
                continue
            if v["verdict"] == VERDICT_USED:
                receipt["used"] += 1
                if usage_on and mem.id not in judged_before:
                    if mem.id not in credited_before and receipt["credited"] < cap:
                        credit_usage(mem, now)
                        receipt["credited"] += 1
                    log_event(
                        session, ACTION_USAGE_JUDGED, mem,
                        actor_agent=JUDGE_ACTOR, actor_session=sid,
                    )
                if factor > 0 and behavioral.record_support(
                    session, mem, source=behavioral.SOURCE_JUDGED_USE,
                    project_key_=pkey, session_key=sid, now=now,
                    weight_factor=factor,
                ):
                    receipt["support"] += 1
            elif v["verdict"] == VERDICT_CONTRADICTED:
                receipt["contradicted"] += 1
                if behavioral.record_contra(
                    session, mem, source=behavioral.SOURCE_JUDGED_CONTRA,
                    project_key_=pkey, session_key=sid, now=now,
                ):
                    receipt["contra"] += 1
        log_event(
            session, ACTION_SESSION_JUDGED,
            actor_agent=JUDGE_ACTOR, actor_session=sid,
        )
        receipt["corroborated"] = corroborated
        return receipt
    except Exception as exc:
        # Rows may already sit in the session half-applied: let the caller
        # (the drain, which rolls the whole job back and retries it) decide.
        logger.debug("usage_judge: apply failed: %s", exc)
        raise
