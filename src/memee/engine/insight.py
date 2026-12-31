"""Proactive insight — a daily brief that thinks, not a memory list (idea #2).

Memee already runs the machinery (dream connects + finds contradictions,
repetition flags stale canon, confidence tracks failing lessons, the changelog
sees what moved). What it never did was turn that into an *insight-first* brief:
not "here are 5 memories" but "you've hit this problem three times this week",
"these two canon rules contradict each other — resolve it", "this lesson is
failing — revise or retire it".

Every item carries a one-line recommendation. Everything is scoped to the active
brain's circulating rows — the same chokepoint every read uses.

Two things sit on top of that skeleton:

* **Synthesis** (:func:`synthesize_insight`). The four sections are separate
  lists, but they are frequently the *same* problem seen from four angles: the
  contradiction, the lesson that keeps failing and the tag that spiked all point
  at one thing you keep getting wrong. Templates cannot say that; a model can.
  The local model (oMLX / Ornith via :mod:`memee.engine.llm_extract`) gets the
  structured signals and returns a few sentences of connected narrative, printed
  *before* the bullets — the bullets become the evidence. It fails safe: no
  endpoint, no key, a timeout, garbage back — the brief renders exactly as it
  did before, with no error and no delay beyond one short timeout.

* **Memory** (:func:`ack` / :func:`snooze`). The brief is derived state, so an
  item disappears the moment its condition is gone — a resolved contradiction is
  auto-resolved, no bookkeeping. What derived state cannot express is "I know,
  stop telling me", and without that the same three bullets are read out every
  morning. ``insight_events`` is that channel, keyed by a stable
  ``section:ref`` key. Acking an item that points at a memory also records an
  impact event: acting on an insight is the memory being *used*, and Memee
  should be able to prove insights are worth something.
"""

from __future__ import annotations

import logging
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_
from sqlalchemy.orm import Session

from memee.storage.models import (
    DEFAULT_BRAIN_ID,
    InsightEvent,
    MaturityLevel,
    Memory,
    current_brain_id,
)

logger = logging.getLogger(__name__)

# A lesson invalidated this often, and more than half the time, is actively
# misleading — dream's failure-driven revision targets the same threshold.
_FAILING_MIN_INVALIDATIONS = 3
_FAILING_RATIO = 0.5
# A tag appearing on this many NEW memories in the window is a theme, not noise.
_THEME_MIN = 3
_MAX_PER_SECTION = 5

# Tags that describe a memory's PROVENANCE or housekeeping state, not its
# subject. An import stamps every row with ``import`` / ``import:<source>`` /
# ``consolidated`` / ``background`` / ``profile``; dream/lifecycle add
# ``needs-review``. On a freshly imported brain these dominate the tag counts
# and surfaced as "recurring themes" — pure noise. A theme is what the user
# kept *working on*, never how the row got there.
_PROVENANCE_TAGS = frozenset({
    "import", "consolidated", "background", "profile", "project", "misc",
    "noise", "needs-review", "decision", "lesson", "pattern", "anti-pattern",
})


def _is_provenance_tag(tag: str) -> bool:
    return tag in _PROVENANCE_TAGS or tag.startswith(("import:", "project:"))

# Bounded by ``InsightEvent.key``'s column width.
_MAX_KEY = 500

STATUS_ACK = "ack"
STATUS_SNOOZED = "snoozed"
STATUS_SHOWN = "shown"


def _scoped(session: Session, query):
    from memee.storage.brains import active_brain
    from memee.storage.staging import active_memories

    return active_brain(active_memories(query))


def _scoped_memory(session: Session, memory_id: str | None):
    """One memory by id, but only if it is readable in the active brain.

    A ``contradicts`` edge can point at a row in another brain (edges carry no
    brain of their own). Resolving it with a bare ``session.get`` would print
    the other namespace's title into this brain's brief, so the counterparty
    goes through the same chokepoint every other read uses.
    """
    if not memory_id:
        return None
    return _scoped(session, session.query(Memory).filter(Memory.id == memory_id)).first()


def _unresolved_contradictions(session: Session) -> list[dict]:
    """Canon/active memories flagged has_conflict — a knowledge base at war with
    itself. Pair each with its counterparty via the ``contradicts`` edge."""
    from memee.storage.models import MemoryConnection

    flagged = (
        _scoped(session, session.query(Memory).filter(Memory.has_conflict.is_(True)))
        .order_by(Memory.confidence_score.desc())
        .limit(_MAX_PER_SECTION)
        .all()
    )
    items = []
    for m in flagged:
        edge = (
            session.query(MemoryConnection)
            .filter(
                MemoryConnection.relationship_type == "contradicts",
                (MemoryConnection.source_id == m.id)
                | (MemoryConnection.target_id == m.id),
            )
            .first()
        )
        other = None
        if edge is not None:
            other_id = edge.target_id if edge.source_id == m.id else edge.source_id
            # Out-of-brain counterparty → no title, no detail line.
            other = _scoped_memory(session, other_id)
        items.append({
            "headline": f"“{m.title}” conflicts with existing canon",
            "detail": (f"↔ “{other.title}”" if other else
                       "flagged as contradicting canon"),
            "action": "Decide which holds and invalidate or revise the other.",
            "ref": m.id,
        })
    return items


def _failing_lessons(session: Session) -> list[dict]:
    """Lessons whose invalidations outweigh their validations — actively
    misleading knowledge that should be revised or retired."""
    rows = (
        _scoped(session, session.query(Memory).filter(
            Memory.invalidation_count >= _FAILING_MIN_INVALIDATIONS,
            Memory.maturity != MaturityLevel.DEPRECATED.value,
        ))
        .all()
    )
    items = []
    for m in rows:
        val = int(m.validation_count or 0)
        inval = int(m.invalidation_count or 0)
        total = val + inval
        if total and inval / total >= _FAILING_RATIO:
            items.append({
                "headline": f"“{m.title}” is failing",
                "detail": f"invalidated {inval}× vs {val} confirmations",
                "action": "Revise it to match reality, or retire it (memee forget).",
                "ref": m.id,
                "ratio": inval / total,
            })
    items.sort(key=lambda x: x["ratio"], reverse=True)
    return items[:_MAX_PER_SECTION]


def _stale_canon(session: Session) -> list[dict]:
    """Canon overdue for re-validation — canon must stay falsifiable."""
    from memee.engine.repetition import select_verify_candidates

    items = []
    for m in select_verify_candidates(session, limit=_MAX_PER_SECTION):
        items.append({
            "headline": f"“{m.title}” is canon but unverified",
            "detail": "no recent re-validation — is it still true?",
            "action": "Re-confirm it in a task, or let it decay.",
            "ref": m.id,
        })
    return items


def _recurring_themes(session: Session, cutoff: datetime) -> list[dict]:
    """Tags spiking on NEW memories this window — what you kept hitting."""
    recent = (
        _scoped(session, session.query(Memory).filter(Memory.created_at >= cutoff))
        .all()
    )
    counter: Counter = Counter()
    for m in recent:
        for t in {(t or "").strip().lower() for t in (m.tags or [])} - {""}:
            if _is_provenance_tag(t):
                continue
            counter[t] += 1
    items = []
    for tag, n in counter.most_common(_MAX_PER_SECTION):
        if n < _THEME_MIN:
            break
        items.append({
            "headline": f"“{tag}” came up {n}× this week",
            "detail": "a recurring theme across recent work",
            "action": f"Worth a canon rule? `memee search {tag}` to see the cluster.",
            "ref": None,
            # No memory behind a theme, so the tag itself is the stable handle
            # — and it is something a human can actually type at an ack.
            "slug": tag,
        })
    return items


# ── Item identity + ack/snooze state ──────────────────────────────────────


def item_key(section: str, item: dict) -> str:
    """The stable key an ack or a snooze is recorded against.

    ``ref`` (a memory id) when the item has one, else the item's ``slug`` (a
    theme's tag), else the headline. Truncated to the column width.
    """
    ref = item.get("ref") or item.get("slug") or item.get("headline") or ""
    return f"{section}:{ref}"[:_MAX_KEY]


def _brain_clause(brain_id: str | None = None):
    """This ack belongs to ``brain_id`` (the default brain also admits NULL, so
    a legacy pre-brain_id row stays visible there). Mirrors context_store /
    episodes — silencing an item in one brain must not silence another's."""
    bid = brain_id or current_brain_id()
    if bid == DEFAULT_BRAIN_ID:
        return or_(InsightEvent.brain_id == bid, InsightEvent.brain_id.is_(None))
    return InsightEvent.brain_id == bid


def suppressed_keys(session: Session, *, now: datetime | None = None) -> set[str]:
    """Keys the operator has already answered: acked for good, or snoozed into
    the future. Everything else is fair game for today's brief."""
    now = now or datetime.now(timezone.utc)
    try:
        rows = (
            session.query(InsightEvent)
            .filter(
                _brain_clause(),
                InsightEvent.status.in_((STATUS_ACK, STATUS_SNOOZED)),
            )
            .all()
        )
    except Exception as exc:  # pragma: no cover — a missing table must not
        # break the brief on a DB that predates the bootstrap.
        logger.debug("insight state unavailable: %s", exc)
        return set()

    out: set[str] = set()
    for row in rows:
        if row.status == STATUS_ACK:
            out.add(row.key)
            continue
        until = row.until
        if until is None:
            continue
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        if until > now:
            out.add(row.key)
    return out


def _raw_sections(session: Session, cutoff: datetime) -> dict:
    return {
        "contradictions": _unresolved_contradictions(session),
        "failing": _failing_lessons(session),
        "stale_canon": _stale_canon(session),
        "themes": _recurring_themes(session, cutoff),
    }


def generate_insight(
    session: Session, *, days: int = 7, include_suppressed: bool = False
) -> dict:
    """The synthesized brief. Each section is a list of {headline, detail,
    action, ref, key} items; empty sections are omitted by the formatter.

    Items the operator acked, or snoozed until a future date, are dropped —
    unless ``include_suppressed`` (which the ack/snooze resolver needs, since
    it has to find an item in order to silence it).
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    sections = _raw_sections(session, cutoff)
    hidden = set() if include_suppressed else suppressed_keys(session)

    data: dict = {"period_days": days}
    for name, items in sections.items():
        kept = []
        for it in items:
            it["key"] = item_key(name, it)
            if it["key"] in hidden:
                continue
            kept.append(it)
        data[name] = kept
    return data


# ── ack / snooze ──────────────────────────────────────────────────────────


def _resolve_targets(
    session: Session, token: str, *, days: int = 7
) -> list[tuple[str, str | None]]:
    """``token`` → the ``(key, memory_id)`` pairs it names.

    A token is either a full item key (``failing:<memory-id>``, as printed by
    the brief) or a memory hash / prefix, which silences every item the brief
    currently raises about that memory. An unknown key is still honoured
    verbatim — the operator may be acking something yesterday's brief showed —
    but an unknown *hash* resolves to nothing, so a typo is not silently
    recorded as a permanent ack.
    """
    token = (token or "").strip()
    if not token:
        return []

    data = generate_insight(session, days=days, include_suppressed=True)
    everything = [
        it for key in ("contradictions", "failing", "stale_canon", "themes")
        for it in data.get(key) or []
    ]

    exact = [(it["key"], it.get("ref")) for it in everything if it["key"] == token]
    if exact:
        return exact

    if ":" in token:
        # A key we no longer raise. Record it anyway; resolve the memory if the
        # suffix happens to be one.
        suffix = token.split(":", 1)[1]
        mem = session.get(Memory, suffix) if suffix else None
        return [(token[:_MAX_KEY], mem.id if mem else None)]

    # A memory hash / prefix, or a theme's tag.
    lowered = token.lower()
    matches = [
        (it["key"], it["ref"]) for it in everything
        if (it.get("ref") and str(it["ref"]).lower().startswith(lowered))
        or (it.get("slug") and str(it["slug"]).lower() == lowered)
    ]
    return matches


def _existing(session: Session, key: str, status: str) -> InsightEvent | None:
    return (
        session.query(InsightEvent)
        .filter(_brain_clause(), InsightEvent.key == key,
                InsightEvent.status == status)
        .first()
    )


def ack(
    session: Session, token: str, *, days: int = 7, agent: str = "cli"
) -> dict:
    """Mark what ``token`` names as handled — it stops appearing.

    Acking an item that points at a memory also records a
    ``knowledge_reused`` impact event against it: the operator read the brief
    and acted, which is precisely the memory doing its job. That closes the
    loop — ``memee status`` can show that insights, not just searches, produce
    value.
    """
    from memee.engine.impact import ImpactType, record_impact

    targets = _resolve_targets(session, token, days=days)
    keys: list[str] = []
    impacts = 0
    for key, memory_id in targets:
        if _existing(session, key, STATUS_ACK) is None:
            session.add(InsightEvent(
                key=key, memory_id=memory_id, status=STATUS_ACK,
            ))
        keys.append(key)
        if memory_id and session.get(Memory, memory_id) is not None:
            record_impact(
                session,
                memory_id,
                impact_type=ImpactType.KNOWLEDGE_REUSED.value,
                agent=agent,
                trigger="memee insight",
                memory_shown=key,
                agent_action="acknowledged the insight item",
                outcome="handled — item acked, no longer surfaced",
            )
            impacts += 1
    session.commit()
    return {"keys": keys, "impacts": impacts}


def snooze(
    session: Session, token: str, *, days: int = 7, window_days: int = 7
) -> dict:
    """Hide what ``token`` names for ``days`` days. No impact is recorded —
    "not now" is not the same statement as "handled"."""
    until = datetime.now(timezone.utc) + timedelta(days=max(1, int(days or 1)))
    targets = _resolve_targets(session, token, days=window_days)
    keys: list[str] = []
    for key, memory_id in targets:
        row = _existing(session, key, STATUS_SNOOZED)
        if row is None:
            session.add(InsightEvent(
                key=key, memory_id=memory_id, status=STATUS_SNOOZED, until=until,
            ))
        else:
            row.until = until
        keys.append(key)
    session.commit()
    return {"keys": keys, "until": until}


# ── LLM synthesis: connect the dots ───────────────────────────────────────

# Deliberately short. `memee insight` is something you run in the morning; a
# model that has to be woken up must not hold the terminal for three minutes,
# and the bullets below are a complete brief on their own.
_SYNTH_TIMEOUT = 25.0
_MAX_NARRATIVE_CHARS = 2000

_SYNTH_SYSTEM = (
    "You are the analyst for a personal work-memory system. Its user may be in "
    "ANY profession — a lawyer, doctor, accountant, teacher, engineer, "
    "marketer, researcher — so never assume the domain and never use jargon "
    "the signals do not contain.\n\n"
    "You are given this period's structured signals: contradictions between "
    "stored rules, lessons that keep being invalidated, canon that is overdue "
    "for re-verification, and themes that recurred.\n\n"
    "Write 3 to 6 sentences of plain prose that CONNECT them: what recurs, "
    "which contradiction, failing lesson or theme are actually the SAME "
    "underlying problem, and finish with the single most valuable thing to do "
    "next. Refer to items by their quoted titles. Do not invent anything the "
    "signals do not state, do not simply list the items back, and do not "
    "speculate about causes you cannot see.\n\n"
    "Respond with the prose only: no preamble, no headings, no bullet points, "
    "no markdown."
)


def render_signals(data: dict) -> str:
    """The structured signals as compact text for the model. Secret-redacted:
    the model is local, but the discipline is not conditional on that."""
    from memee.redaction import redact_secrets

    lines: list[str] = [f"Period: last {data.get('period_days', 7)} days"]
    for key, label in (
        ("contradictions", "Contradictions"),
        ("failing", "Failing lessons"),
        ("stale_canon", "Canon overdue for re-verification"),
        ("themes", "Recurring themes"),
    ):
        items = data.get(key) or []
        if not items:
            continue
        lines.append(f"\n{label}:")
        for it in items:
            lines.append(f"- {it.get('headline', '')} ({it.get('detail', '')})")
    return redact_secrets("\n".join(lines))


def build_synthesis_messages(data: dict) -> list[dict]:
    """The chat messages for one synthesis call."""
    return [
        {"role": "system", "content": _SYNTH_SYSTEM},
        {"role": "user", "content": (
            "Here are this period's signals from my work memory. Connect them "
            "into a short narrative and tell me the one thing most worth "
            f"doing.\n\n{render_signals(data)}"
        )},
    ]


_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def _clean_narrative(reply: str) -> str:
    """Strip a thinking model's reasoning and any markdown scaffolding."""
    text = _THINK_RE.sub("", reply or "")
    # An unterminated <think> block: keep whatever follows the last closer.
    if "</think>" in text.lower():
        idx = text.lower().rindex("</think>") + len("</think>")
        text = text[idx:]
    elif "<think>" in text.lower():
        text = text[: text.lower().index("<think>")]
    text = text.replace("```", "").strip()
    # Drop leading markdown headings/bullets if the model ignored the brief.
    lines = [ln.lstrip("#-*• ").rstrip() for ln in text.splitlines()]
    text = "\n".join(ln for ln in lines if ln).strip()
    return text[:_MAX_NARRATIVE_CHARS]


def llm_enabled() -> bool:
    """``MEMEE_INSIGHT_LLM=0`` (or false/no/off) is the kill switch."""
    raw = (os.environ.get("MEMEE_INSIGHT_LLM") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def synthesize_insight(
    session: Session,
    data: dict,
    *,
    base_url: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
) -> str | None:
    """3–6 sentences of connected narrative from the local model, or ``None``.

    ``None`` on every failure mode — kill switch set, nothing to say, endpoint
    down, timeout, empty reply — and the caller renders today's bullets
    unchanged. This function never raises: a brief that dies because a model
    was asleep is worse than a brief with no narrative.
    """
    if not llm_enabled():
        return None
    if not any(data.get(k) for k in ("contradictions", "failing",
                                     "stale_canon", "themes")):
        return None

    from memee.engine.llm_extract import chat_completion

    try:
        reply = chat_completion(
            build_synthesis_messages(data),
            base_url=base_url,
            model=model,
            timeout=_SYNTH_TIMEOUT if timeout is None else timeout,
            retries=0,
        )
    except Exception as exc:
        logger.debug("insight synthesis unavailable: %s", exc)
        return None

    if not isinstance(reply, str):
        return None
    narrative = _clean_narrative(reply)
    return narrative or None


# ── Rendering ─────────────────────────────────────────────────────────────


_SECTION_TITLES = [
    ("contradictions", "⚠ Unresolved contradictions"),
    ("failing", "📉 Failing lessons"),
    ("stale_canon", "🕸 Canon due for a re-check"),
    ("themes", "🔁 Recurring this week"),
]


def format_insight(data: dict, narrative: str | None = None) -> str:
    """Punchy, insight-first render. Says so plainly when nothing needs attention.

    When a narrative is available (``narrative``, else ``data["narrative"]``)
    it leads: the connected picture first, the bullets underneath as the
    evidence behind it.
    """
    narrative = narrative if narrative is not None else data.get("narrative")
    sections = [(title, data.get(key) or []) for key, title in _SECTION_TITLES]
    total = sum(len(items) for _title, items in sections)

    lines = [f"# Memee insight — last {data['period_days']} days", ""]
    if total == 0:
        lines.append(
            "Nothing needs your attention: no contradictions, no failing "
            "lessons, no canon overdue for a re-check. Your memory is healthy."
        )
        return "\n".join(lines) + "\n"

    if narrative:
        lines.append("## The picture")
        lines.append(narrative.strip())
        lines.append("")

    for title, items in sections:
        if not items:
            continue
        lines.append(f"## {title}")
        for it in items:
            ref = f"  [mem:{it['ref'][:8]}]" if it.get("ref") else ""
            lines.append(f"- **{it['headline']}** — {it['detail']}.{ref}")
            lines.append(f"  → {it['action']}")
        lines.append("")

    # One line, not one per bullet: the brief must stay readable. Both the
    # printed [mem:…] hash and the full section:ref key resolve at the ack.
    lines.append(
        "Handled one? `memee insight ack <hash>` — or "
        "`memee insight snooze <hash> --days 30` to hear it again later."
    )
    return "\n".join(lines).rstrip() + "\n"
