"""Memee interviews you — one short question, at most once a day.

Every other growth path in Memee is passive: an agent records what it learned,
the transcript miner picks up a correction, dream connects what is already
there. All of it depends on the knowledge existing somewhere first. The one
thing Memee cannot derive is what only the operator knows — which of two
contradicting rules actually holds, what was decided about the thing they keep
working on, whether a two-year-old canon rule is still true.

So Memee asks. Once. And the *asking* is the risky part: a system that
interrupts is a system that gets uninstalled, so the non-intrusion contract is
as much of the feature as the question is.

**The contract**

1. **Non-intrusive by construction.** The question is *minted* by the nightly
   dream pass (``engine/proactive.run_interview_pass``) or by the operator
   running ``memee interview`` / the ``interview`` MCP tool. The single-line
   teaser inside ``memee insight`` appears only when ``MEMEE_INTERVIEW=1``.
   An agent session never sees the question itself — an agent mid-task has
   nothing to gain from being interviewed. The one agent-facing trace is a
   pointer, ``1 question waiting — memee interview``, shown at most once a day
   in the SessionStart briefing (never per prompt); ``MEMEE_DREAM_INTERVIEW=0``
   removes both the nightly minting and the pointer.
2. **One question a day** (``MEMEE_INTERVIEW_MAX_PER_DAY``, default 1),
   persisted in ``interview_questions``. Answer it and the same day's second
   run says "nothing more today".
3. **Trivial to dismiss.** ``skip`` — never this question again. ``later`` (or
   a bare Enter) — snoozed, default 7 days. Nothing is ever re-asked after a
   skip, and an answered question is closed for good.
4. **Only when it is worth it.** A question needs a concrete signal behind it
   *and* an answer Memee can turn into knowledge. Nothing qualifying → "Nothing
   worth asking today." There are no filler questions, and a question is never
   invented to fill the daily slot.
5. **Kill switches.** ``MEMEE_INTERVIEW=0`` disables even the explicit command;
   ``MEMEE_QUIET=1`` silences it along with every other proactive surface.

**The questions**, in priority order — highest information gain first
(``contradiction`` > ``forget`` > ``still_true`` > ``theme``):

``forget``
    Negative evidence. Memee routed a memory into ≥ 5 briefings in the last
    30 days and nothing ever accepted, cited, applied or validated it. "Forget
    it?" — ``forget`` soft-deprecates (reversible, never a purge), ``keep``
    silences the question for 90 days without touching confidence. Canon,
    validated, authoritative and critical anti-patterns are exempt: they are
    shown by design, so being shown says nothing about them.

``contradiction``
    Two stored rules flagged as contradicting each other. Only the operator can
    say which holds; the answer soft-validates the winner and soft-invalidates
    the loser through the existing confidence paths.

``theme``
    A tag that keeps recurring on new memories while no decision or canon rule
    carries it. That gap is a decision that was made in someone's head and
    never written down; the answer is recorded as a DECISION *through the
    quality gate*, so a two-word answer is rejected like any other thin memory
    — and the question survives to be answered properly.

``still_true``
    An old, high-confidence memory nothing has re-validated. "yes" is a soft
    validation, "no" a soft invalidation. Canon has to stay falsifiable, and
    the cheapest falsifier is the person who wrote it.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_
from sqlalchemy.orm import Session

from memee.storage.models import (
    DEFAULT_BRAIN_ID,
    InterviewQuestion,
    MaturityLevel,
    Memory,
    MemoryType,
    current_brain_id,
)

logger = logging.getLogger(__name__)

STATUS_ASKED = "asked"
STATUS_ANSWERED = "answered"
STATUS_SKIPPED = "skipped"
STATUS_SNOOZED = "snoozed"

KIND_CONTRADICTION = "contradiction"
KIND_THEME = "theme"
KIND_STILL_TRUE = "still_true"
# Negative evidence: shown in briefings again and again, never used by anyone.
KIND_FORGET = "forget"

# Bounded by ``InterviewQuestion.key``'s column width.
_MAX_KEY = 500
# How long a "later" lasts when the operator does not say.
DEFAULT_SNOOZE_DAYS = 7

# A "still true?" question is only worth asking about a memory that is both
# confident enough to matter and old enough to have gone stale.
_STILL_TRUE_MIN_CONFIDENCE = 0.7
_STILL_TRUE_MIN_AGE_DAYS = 30
_STILL_TRUE_UNVERIFIED_DAYS = 60

_CANDIDATE_SCAN = 10

# A "forget?" question rests on negative evidence over a window: shown in at
# least ``MEMEE_FORGET_MIN_SHOWN`` briefings in the last
# ``MEMEE_FORGET_WINDOW_DAYS`` and never accepted, cited, applied or validated
# in that time. ``FORGET_KEEP_DAYS`` is how long a human "keep" silences the
# question — long enough not to nag, short enough that a memory nobody ever
# uses comes back up for review.
_FORGET_WINDOW_DAYS_DEFAULT = 30
_FORGET_MIN_SHOWN_DEFAULT = 5
FORGET_KEEP_DAYS = 90
FORGET_REASON = "interview:forget"
# Most-shown memory ids pulled from telemetry before the per-row filters run.
_FORGET_SCAN = 50

_FALSEY = ("0", "false", "no", "off")
_TRUTHY = ("1", "true", "yes", "on")

_YES = {"y", "yes", "ano", "jo", "true", "still true", "still", "1", "correct"}
_NO = {"n", "no", "ne", "nope", "false", "0", "no longer", "not any more",
       "not anymore", "obsolete"}

# A "forget?" answer. Only these words deprecate; a stray "x" or "?" is
# ambiguous and changes nothing. "keep" is *not* validation evidence — it
# touches no confidence, α/β or maturity, it only silences the question.
_FORGET = {"forget", "yes", "y", "ano", "zapomeň", "zapomen"}
_KEEP = {"keep", "no", "n", "ne", "nech", "ponech"}
_LATER = {"later", "l", "snooze", "not now", "později"}
_SKIP = {"skip", "never"}

_HINTS = {
    KIND_CONTRADICTION: "Answer with a word from the one that holds (or 1 / 2).",
    KIND_THEME: "A sentence or two; it is stored as a decision.",
    KIND_STILL_TRUE: "yes / no — or `memee interview --yes` / `--no`.",
    KIND_FORGET: "`forget` (soft, reversible) / `keep` (quiet for "
                 f"{FORGET_KEEP_DAYS} days) / Enter = later.",
}


# ── Switches ──────────────────────────────────────────────────────────────


def quiet() -> bool:
    """``MEMEE_QUIET=1`` — the master "not now" channel, honoured everywhere."""
    return bool(os.environ.get("MEMEE_QUIET"))


def enabled() -> bool:
    """``MEMEE_INTERVIEW=0`` (false/no/off) disables even the explicit command.

    Anything else is enabled *for the explicit command only* — the command is
    itself the opt-in. The passive surface has its own, stricter switch
    (:func:`insight_line_enabled`).
    """
    raw = (os.environ.get("MEMEE_INTERVIEW") or "").strip().lower()
    return raw not in _FALSEY


def insight_line_enabled() -> bool:
    """The one-line teaser inside ``memee insight`` — off unless asked for.

    Requires an explicit ``MEMEE_INTERVIEW=1``: the default (unset) prints
    nothing, because a brief the operator ran to read *their* signals is not an
    invitation to be questioned.
    """
    raw = (os.environ.get("MEMEE_INTERVIEW") or "").strip().lower()
    return raw in _TRUTHY and not quiet()


def max_per_day() -> int:
    """``MEMEE_INTERVIEW_MAX_PER_DAY`` — default 1, never negative."""
    raw = (os.environ.get("MEMEE_INTERVIEW_MAX_PER_DAY") or "").strip()
    if not raw:
        return 1
    try:
        return max(0, int(raw))
    except ValueError:
        return 1


def _int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def forget_window_days() -> int:
    """``MEMEE_FORGET_WINDOW_DAYS`` — the negative-evidence window (default 30)."""
    return _int_env("MEMEE_FORGET_WINDOW_DAYS", _FORGET_WINDOW_DAYS_DEFAULT)


def forget_min_shown() -> int:
    """``MEMEE_FORGET_MIN_SHOWN`` — briefings a memory must have been routed
    into, unused, before Memee asks about it (default 5)."""
    return _int_env("MEMEE_FORGET_MIN_SHOWN", _FORGET_MIN_SHOWN_DEFAULT)


# ── Brain-scoped state ────────────────────────────────────────────────────


def _scoped(session: Session, query):
    """Active, circulating, this-brain memories — the one read chokepoint."""
    from memee.storage.brains import active_brain
    from memee.storage.staging import active_memories

    return active_brain(active_memories(query))


def _readable(session: Session, memory_id: str | None) -> Memory | None:
    """One memory by id — but only if the active brain may read it.

    ``contradicts`` edges carry no brain of their own, so an edge can point at
    a row that lives in another namespace. Every place the interview touches
    the counterparty of a contradiction resolves it through here: a question
    must never quote another brain's title, and answering must never validate
    or invalidate a row this brain cannot even see.
    """
    if not memory_id:
        return None
    return _scoped(session, session.query(Memory).filter(
        Memory.id == memory_id)).first()


def _exists(session: Session, memory_id: str | None) -> bool:
    """Does the row exist at all (any brain)? Distinguishes "purged" from
    "not mine" — the first closes the question, the second refuses it."""
    if not memory_id:
        return False
    return session.query(Memory.id).filter(
        Memory.id == memory_id).first() is not None


def _brain_clause(brain_id: str | None = None):
    """This question belongs to ``brain_id`` (the default brain also admits a
    legacy NULL). Mirrors ``insight._brain_clause``: a question skipped in one
    brain must not be silenced in another."""
    bid = brain_id or current_brain_id()
    if bid == DEFAULT_BRAIN_ID:
        return or_(InterviewQuestion.brain_id == bid,
                   InterviewQuestion.brain_id.is_(None))
    return InterviewQuestion.brain_id == bid


def _rows(session: Session) -> list[InterviewQuestion]:
    try:
        return (
            session.query(InterviewQuestion)
            .filter(_brain_clause())
            .order_by(InterviewQuestion.asked_at.desc())
            .all()
        )
    except Exception as exc:  # pragma: no cover — a DB predating the bootstrap
        logger.debug("interview state unavailable: %s", exc)
        return []


def _now() -> datetime:
    """Now, aware, in the *operator's* timezone.

    The daily budget is a promise to a human ("at most one question a day"), so
    the day it buckets by has to be the human's day. Bucketing by UTC midnight
    refilled the budget at 01:00 for an operator in UTC+1 and starved it until
    01:00 for one in UTC-1.
    """
    return datetime.now().astimezone()


def _day_start(now: datetime) -> datetime:
    """Midnight of ``now``'s own day, in ``now``'s own timezone."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def suppressed_keys(session: Session, *, now: datetime | None = None) -> set[str]:
    """Questions that must not be asked: skipped for good, already answered,
    or snoozed into the future."""
    now = now or _now()
    out: set[str] = set()
    for row in _rows(session):
        kept_until = _kept_until(row)
        if kept_until is not None:
            # A "keep" on a forget question is answered *for a while*: the
            # memory is left alone for FORGET_KEEP_DAYS, then — if it is still
            # being shown and still never used — it is fair to ask again.
            if kept_until > now:
                out.add(row.key)
        elif row.status in (STATUS_SKIPPED, STATUS_ANSWERED):
            out.add(row.key)
        elif row.status == STATUS_SNOOZED:
            until = _aware(row.until)
            if until is not None and until > now:
                out.add(row.key)
    return out


def _kept_until(row: InterviewQuestion) -> datetime | None:
    """The "kept" marker of an answered forget question: ``until`` on an
    *answered* row of kind ``forget`` is "do not ask about this memory again
    before this date". Reuses the existing column — no schema change."""
    if row.kind != KIND_FORGET or row.status != STATUS_ANSWERED:
        return None
    return _aware(row.until)


def _open_row(session: Session) -> InterviewQuestion | None:
    """The question already on the table — asked and neither answered nor
    dismissed. Re-showing it costs no new daily slot: it is the same question."""
    for row in _rows(session):
        if row.status == STATUS_ASKED:
            return row
    return None


def _asked_today(session: Session, *, now: datetime | None = None) -> int:
    now = now or _now()
    start = _day_start(now)
    count = 0
    for row in _rows(session):
        asked = _aware(row.asked_at)
        if asked is not None and asked >= start:
            count += 1
    return count


def open_question(session: Session) -> dict | None:
    """The question already on the table, or ``None``.

    Read-only and side-effect free — unlike :func:`next_question`, it never
    mints one. ``memee interview --skip`` / ``--later`` go through here: you
    cannot dismiss a question you were never shown.
    """
    row = _open_row(session)
    return _as_dict(row, session) if row is not None else None


def _options_for(session: Session | None, row: InterviewQuestion) -> list:
    """The closed set of answers a client may offer as buttons. A theme has
    none (free text); a contradiction offers the two titles it can still
    read; the yes/no kinds offer their words."""
    if row.kind == KIND_STILL_TRUE:
        return ["yes", "no"]
    if row.kind == KIND_FORGET:
        return ["forget", "keep", "later"]
    if row.kind == KIND_CONTRADICTION and session is not None:
        parts = row.key.split(":")
        titles = []
        for mid in parts[1:3]:
            m = _readable(session, mid)
            if m is not None:
                titles.append(m.title)
        return titles
    return []


def _as_dict(row: InterviewQuestion, session: Session | None = None) -> dict:
    """One question, in the shape every surface shares (CLI, REST, app):

    ``{"id", "key", "kind", "text", "hint", "memory": {"id","title"} | None,
    "options": [...]}`` — plus the legacy ``question`` / ``memory_ref`` /
    ``status`` / ``asked_at`` fields the CLI and older callers read.
    ``memory`` is filled only when the subject is readable in the active
    brain; ``session`` is optional so a bare row can still be rendered.
    """
    memory = None
    if session is not None and row.memory_ref:
        m = _readable(session, row.memory_ref)
        if m is not None:
            memory = {"id": m.id, "title": m.title}
    return {
        "id": row.id,
        "key": row.key,
        "kind": row.kind,
        "text": row.question,
        "question": row.question,
        "hint": _HINTS.get(row.kind, ""),
        "memory": memory,
        "memory_ref": row.memory_ref,
        "options": _options_for(session, row),
        "status": row.status,
        "asked_at": row.asked_at,
    }


def _find(session: Session, key: str) -> InterviewQuestion | None:
    """The most recent row for ``key`` in this brain, or a prefix match on it
    (so an operator can type the visible part of a long key)."""
    key = (key or "").strip()
    if not key:
        return None
    rows = _rows(session)
    for row in rows:
        if row.key == key:
            return row
    matches = [r for r in rows if r.key.startswith(key)]
    return matches[0] if len(matches) == 1 else None


# ── Candidate questions ───────────────────────────────────────────────────


def _contradiction_candidate(session: Session, hidden: set[str]) -> dict | None:
    """Two rules at war. Only the operator can settle it."""
    from memee.storage.models import MemoryConnection

    flagged = (
        _scoped(session, session.query(Memory).filter(
            Memory.has_conflict.is_(True),
            Memory.maturity != MaturityLevel.DEPRECATED.value,
        ))
        .order_by(Memory.confidence_score.desc())
        .limit(_CANDIDATE_SCAN)
        .all()
    )
    for m in flagged:
        edge = (
            session.query(MemoryConnection)
            .filter(
                MemoryConnection.relationship_type == "contradicts",
                or_(MemoryConnection.source_id == m.id,
                    MemoryConnection.target_id == m.id),
            )
            .first()
        )
        if edge is None:
            continue
        other_id = edge.target_id if edge.source_id == m.id else edge.source_id
        # Out of this brain (or staged/deprecated) — not a question we may ask.
        other = _readable(session, other_id)
        if other is None or other.id == m.id:
            continue
        # Key on the *pair*, order-independent, so the same clash is one
        # question no matter which side the scan reaches first.
        a, b = sorted((m.id, other.id))
        key = f"{KIND_CONTRADICTION}:{a}:{b}"[:_MAX_KEY]
        if key in hidden:
            continue
        first, second = (m, other) if m.id == a else (other, m)
        return {
            "key": key,
            "kind": KIND_CONTRADICTION,
            "memory_ref": first.id,
            "question": (
                f"Which holds: “{first.title}” or “{second.title}”?"
            ),
            "hint": "Answer with a word from the one that holds (or 1 / 2).",
            "options": [first.title, second.title],
        }
    return None


def _has_decision_or_canon(session: Session, tag: str) -> bool:
    """Is this theme already written down as a decision or a canon rule?"""
    rows = (
        _scoped(session, session.query(Memory).filter(
            or_(Memory.type == MemoryType.DECISION.value,
                Memory.maturity == MaturityLevel.CANON.value),
            Memory.maturity != MaturityLevel.DEPRECATED.value,
        ))
        .all()
    )
    tag = tag.strip().lower()
    for m in rows:
        if any((t or "").strip().lower() == tag for t in (m.tags or [])):
            return True
    return False


def _theme_candidate(session: Session, hidden: set[str], *, days: int) -> dict | None:
    """A tag that keeps recurring with nothing decided about it.

    The themes come from ``memee insight`` — same signal, same provenance-tag
    filtering, same ack/snooze suppression — so acking a theme in the brief
    also stops Memee asking about it.
    """
    from memee.engine.insight import generate_insight

    try:
        data = generate_insight(session, days=days)
    except Exception as exc:  # pragma: no cover — the brief must never block
        logger.debug("interview themes unavailable: %s", exc)  # a question
        return None

    for item in data.get("themes") or []:
        tag = (item.get("slug") or "").strip()
        if not tag:
            continue
        key = f"{KIND_THEME}:{tag}"[:_MAX_KEY]
        if key in hidden:
            continue
        if _has_decision_or_canon(session, tag):
            continue
        return {
            "key": key,
            "kind": KIND_THEME,
            "memory_ref": None,
            "question": (
                f"You keep working on “{tag}” — what have you decided about it?"
            ),
            "hint": "A sentence or two; it is stored as a decision.",
            "tag": tag,
        }
    return None


def _still_true_candidate(session: Session, hidden: set[str]) -> dict | None:
    """An old, confident memory nothing has re-checked."""
    now = datetime.now(timezone.utc)
    created_before = now - timedelta(days=_STILL_TRUE_MIN_AGE_DAYS)
    verified_before = now - timedelta(days=_STILL_TRUE_UNVERIFIED_DAYS)

    rows = (
        _scoped(session, session.query(Memory).filter(
            Memory.confidence_score >= _STILL_TRUE_MIN_CONFIDENCE,
            Memory.maturity != MaturityLevel.DEPRECATED.value,
            Memory.created_at <= created_before,
            or_(Memory.last_validated_at.is_(None),
                Memory.last_validated_at <= verified_before),
        ))
        .order_by(Memory.confidence_score.desc())
        .limit(_CANDIDATE_SCAN)
        .all()
    )
    for m in rows:
        key = f"{KIND_STILL_TRUE}:{m.id}"[:_MAX_KEY]
        if key in hidden:
            continue
        return {
            "key": key,
            "kind": KIND_STILL_TRUE,
            "memory_ref": m.id,
            "question": f"Still true: “{m.title}”?",
            "hint": "yes / no — or `memee interview --yes` / `--no`.",
        }
    return None


def _forget_candidate(session: Session, hidden: set[str]) -> dict | None:
    """A memory Memee keeps routing into briefings that nothing ever uses.

    The strongest signal Memee has is negative: the router chose this row for
    ≥ ``MEMEE_FORGET_MIN_SHOWN`` briefings in the last
    ``MEMEE_FORGET_WINDOW_DAYS`` and no agent accepted it (``search_feedback``),
    cited it (``memee cite --confirm`` / a transcript citation → audit
    ``validate_cited``; legacy rows ``validate``), was credited for it
    (outcome learning → ``validate_implicit``, tool-grounded transcript use →
    ``usage_grounded``), applied it
    (``last_applied_at``) or validated it (``last_validated_at``) in that
    window. Pruning those keeps the brain lean and the briefing quiet.

    Exempt by design: authoritative rows, ``canon`` / ``validated`` maturity,
    and critical anti-patterns — those are pushed into every briefing whatever
    the task (Layer 0), so "shown often" is not evidence about them.

    Brain-scoped and circulating only (``_scoped``). Ranked by shown-count
    desc, then oldest first. The shown ids come from
    ``search_ranking_snapshots`` joined to briefing ``search_events`` — a
    real table, so the count is one GROUP BY capped at ``_FORGET_SCAN`` ids.
    """
    from sqlalchemy import func

    from memee.engine.telemetry import BRIEFING_MARKER
    from memee.storage.audit import USAGE_CREDIT_ACTIONS, memories_with_action
    from memee.storage.models import SearchEvent, SearchRankingSnapshot

    now = _now().astimezone(timezone.utc)
    window = forget_window_days()
    cutoff = now - timedelta(days=window)
    min_shown = forget_min_shown()

    shown_count = func.count(func.distinct(SearchEvent.id))
    shown_rows = (
        session.query(SearchRankingSnapshot.memory_id, shown_count)
        .join(SearchEvent, SearchEvent.id == SearchRankingSnapshot.event_id)
        .filter(
            SearchEvent.ranker_version == BRIEFING_MARKER,
            SearchEvent.created_at >= cutoff,
        )
        .group_by(SearchRankingSnapshot.memory_id)
        .having(shown_count >= min_shown)
        .order_by(shown_count.desc())
        .limit(_FORGET_SCAN)
        .all()
    )
    shown = {mid: int(n or 0) for mid, n in shown_rows if mid}
    if not shown:
        return None
    ids = list(shown)

    # Anything positive inside the window disqualifies.
    accepted = {
        r[0] for r in session.query(SearchEvent.accepted_memory_id).filter(
            SearchEvent.accepted_memory_id.in_(ids),
            SearchEvent.created_at >= cutoff,
        ).all() if r[0]
    }
    # Any usage verb disqualifies — blanket credit included, as before the
    # 2026-11-14 split (``validate_cited`` / ``usage_grounded`` were logged as
    # ``validate`` / ``validate_implicit`` until then).
    credited = memories_with_action(
        session, USAGE_CREDIT_ACTIONS, since=cutoff, memory_ids=ids,
    )

    rows = _scoped(session, session.query(Memory).filter(
        Memory.id.in_(ids),
        Memory.maturity.notin_([
            MaturityLevel.DEPRECATED.value,
            MaturityLevel.CANON.value,
            MaturityLevel.VALIDATED.value,
        ]),
        or_(Memory.is_authoritative.is_(False),
            Memory.is_authoritative.is_(None)),
        or_(Memory.last_applied_at.is_(None), Memory.last_applied_at < cutoff),
        or_(Memory.last_validated_at.is_(None),
            Memory.last_validated_at < cutoff),
    )).all()

    ranked: list[tuple[int, datetime, Memory]] = []
    for m in rows:
        if m.id in accepted or m.id in credited:
            continue
        ap = getattr(m, "anti_pattern", None)
        if ap is not None and (ap.severity or "").lower() == "critical":
            continue
        key = f"{KIND_FORGET}:{m.id}"[:_MAX_KEY]
        if key in hidden:
            continue
        ranked.append((-shown[m.id], _aware(m.created_at) or now, m))
    if not ranked:
        return None
    ranked.sort(key=lambda t: (t[0], t[1]))
    _, _, m = ranked[0]
    n = shown[m.id]
    return {
        "key": f"{KIND_FORGET}:{m.id}"[:_MAX_KEY],
        "kind": KIND_FORGET,
        "memory_ref": m.id,
        "question": (
            f"Memee has shown you “{m.title}” {n}× in the last {window} days "
            "and nothing ever used it. Forget it?"
        ),
        "hint": _HINTS[KIND_FORGET],
        "options": ["forget", "keep", "later"],
        "shown": n,
    }


def pick_candidate(session: Session, *, days: int = 7) -> dict | None:
    """The single highest-value question, or ``None`` when nothing clears the
    bar. Priority is information gain: an unresolved contradiction beats a
    never-used memory beats a stale confirmation beats an undocumented theme
    (the theme detector is the weakest signal of the four — three mentions of
    a tag — so it goes last)."""
    hidden = suppressed_keys(session)
    for finder in (
        lambda: _contradiction_candidate(session, hidden),
        lambda: _forget_candidate(session, hidden),
        lambda: _still_true_candidate(session, hidden),
        lambda: _theme_candidate(session, hidden, days=days),
    ):
        try:
            candidate = finder()
        except Exception as exc:  # pragma: no cover — never break on a signal
            logger.debug("interview candidate failed: %s", exc)
            continue
        if candidate:
            return candidate
    return None


def next_question(session: Session, *, days: int = 7) -> dict | None:
    """Today's question — at most one, persisted, never a repeat.

    Returns ``None`` (silently, no side effect) when the feature is off, when
    the day's budget is spent, or when no signal is worth a question. An
    already-open question is returned again as-is: re-showing it is the same
    question, so it costs no new daily slot.
    """
    if not enabled() or quiet():
        return None

    open_row = _open_row(session)
    if open_row is not None:
        return _as_dict(open_row, session)

    limit = max_per_day()
    if limit <= 0 or _asked_today(session) >= limit:
        return None

    candidate = pick_candidate(session, days=days)
    if not candidate:
        return None

    # One row per question key: a snooze that expires and is re-asked UPDATES
    # the row it snoozed. Inserting a second one made every snooze cycle grow
    # the table and left ``_find`` choosing between duplicates of one question.
    row = _find(session, candidate["key"])
    if row is None or row.key != candidate["key"]:
        row = InterviewQuestion(key=candidate["key"])
        session.add(row)
    row.question = candidate["question"]
    row.kind = candidate["kind"]
    row.memory_ref = candidate.get("memory_ref")
    row.status = STATUS_ASKED
    row.asked_at = datetime.now(timezone.utc)
    row.until = None
    row.answered_at = None
    session.commit()

    out = _as_dict(row, session)
    for extra in ("hint", "options", "tag", "shown"):
        if extra in candidate:
            out[extra] = candidate[extra]
    return out


# ── Answering ─────────────────────────────────────────────────────────────


def _close(row: InterviewQuestion, *, memory_id: str | None = None) -> None:
    row.status = STATUS_ANSWERED
    row.answered_at = datetime.now(timezone.utc)
    if memory_id:
        row.answered_memory_id = memory_id


def _record_decision(session: Session, row: InterviewQuestion, text: str) -> dict:
    """Turn a theme answer into a DECISION — through the quality gate.

    Same path ``memee decide`` / ``memee record`` take: hard-block check,
    quality gate, provenance stamp, realm classification, the F4 write policy,
    tag index, audit. A thin answer is rejected exactly as a thin memory would
    be, and the question stays ``asked`` so it can be answered properly later —
    losing the question would punish the operator for a short reply.
    """
    from memee.engine.embeddings import write_time_embedding_ok
    from memee.engine.quality_gate import merge_duplicate, run_quality_gate
    from memee.engine.tag_index import sync_memory_tags
    from memee.provenance import stamp
    from memee.redaction import redact_secrets
    from memee.storage.audit import ACTION_RECORD, log_event
    from memee.storage.models import Decision
    from memee.storage.realms import is_hard_blocked

    tag = row.key.split(":", 1)[1] if ":" in row.key else ""
    content = redact_secrets((text or "").strip())
    title = f"Decision on {tag}: {content.splitlines()[0][:140]}" if tag else (
        f"Decision: {content.splitlines()[0][:140]}"
    )

    if is_hard_blocked(f"{title}\n{content}"):
        return {
            "status": "rejected", "key": row.key,
            "issues": ["identity-document, criminal/immigration or credential "
                       "material — Memee never stores this"],
        }

    # ``memee interview`` is a short-lived CLI command — only run the
    # write-time semantic-dedup probe (which loads the embedding model) when
    # this process has opted in or the model is already warm.
    gate = run_quality_gate(
        session, title, content, [tag] if tag else ["decision"],
        MemoryType.DECISION.value, source="human",
        check_semantic=write_time_embedding_ok(),
    )

    if not gate.accepted and gate.merged:
        existing = session.get(Memory, gate.merged_id)
        if existing is not None:
            merge_duplicate(
                session, existing, content, [tag] if tag else [],
                new_title=title, similarity=gate.dedup_similarity,
            )
            _close(row, memory_id=existing.id)
            session.commit()
            return {"status": "merged", "key": row.key,
                    "memory_id": existing.id, "title": existing.title}

    if not gate.accepted:
        # Question preserved deliberately: a rejected answer is not an answer.
        return {"status": "rejected", "key": row.key,
                "issues": list(gate.issues) or ["did not pass the quality gate"]}

    memory = Memory(
        type=MemoryType.DECISION.value,
        title=title,
        content=content,
        tags=[tag] if tag else [],
        confidence_score=gate.initial_confidence,
        source_type=gate.source_type,
        quality_score=gate.quality_score,
    )
    stamp(memory, default_agent="interview")

    from memee import plugins

    plugins.classify_memory(memory)
    allowed, reason = plugins.check_write_allowed(memory, session)
    if not allowed:
        return {"status": "rejected", "key": row.key,
                "issues": [reason or "realm not allowed by policy"]}

    session.add(memory)
    session.flush()
    sync_memory_tags(session, memory)
    session.add(Decision(
        memory_id=memory.id,
        chosen=content[:500],
        alternatives=[],
        criteria=[],
    ))
    log_event(session, ACTION_RECORD, memory)

    _close(row, memory_id=memory.id)
    session.commit()
    return {"status": "recorded", "key": row.key, "memory_id": memory.id,
            "title": memory.title}


#: A substring/prefix match on a shorter answer than this is an accident, not
#: a choice: "y" — which the still-true question trains the operator to type —
#: appears inside "Always use a timeout".
_MIN_MATCH_CHARS = 4


def _resolve_winner(text: str, first: Memory, second: Memory) -> Memory | None:
    """Which of the two the answer names — by ordinal, id prefix, or words.

    Deliberately *narrow*: settling a contradiction invalidates a rule, so
    anything short of an unambiguous choice returns ``None`` and the question
    stays open. Only the two ordinals the hint actually offers are accepted
    ("1"/"2", spelled out); the single letters "a"/"b" were dropped, because
    one stray character must never retire canon. Every other match needs at
    least ``_MIN_MATCH_CHARS`` characters and must fit exactly one side.
    """
    answer = (text or "").strip().lower()
    if not answer:
        return None
    if answer in ("1", "first"):
        return first
    if answer in ("2", "second"):
        return second
    if len(answer) < _MIN_MATCH_CHARS:
        return None
    hits = [m for m in (first, second) if m.id.lower().startswith(answer)]
    if len(hits) == 1:
        return hits[0]
    hits = [m for m in (first, second) if answer in (m.title or "").lower()]
    if len(hits) == 1:
        return hits[0]
    # Fall back to word overlap: the operator quoted part of a title.
    words = {w for w in answer.split() if len(w) > 3}
    scored = [
        (len(words & {w for w in (m.title or "").lower().split() if len(w) > 3}), m)
        for m in (first, second)
    ]
    scored.sort(key=lambda x: x[0], reverse=True)
    if scored[0][0] > scored[1][0]:
        return scored[0][1]
    return None


def _settle_contradiction(session: Session, row: InterviewQuestion,
                          text: str) -> dict:
    """The operator says which rule holds; confidence follows.

    The winner gets a soft validation, the loser a soft invalidation — the
    existing ``confidence`` paths, not a bespoke arithmetic. The winner's
    ``has_conflict`` flag clears (it is no longer in doubt); the loser keeps
    its flag, because it is still the rule that lost and ``memee insight``
    should keep pointing at it until it is revised or retired.
    """
    from memee.engine.confidence import soft_invalidate, soft_validate
    from memee.storage.audit import ACTION_INVALIDATE, ACTION_VALIDATE, log_event

    parts = row.key.split(":")
    ids = parts[1:3] if len(parts) >= 3 else []
    first = _readable(session, ids[0]) if len(ids) > 0 else None
    second = _readable(session, ids[1]) if len(ids) > 1 else None
    if first is None or second is None:
        # Out of scope (another brain, staged, deprecated) — refuse: settling
        # would soft-invalidate a row this brain cannot even read. Nothing is
        # written and the question is NOT closed — it is simply not ours.
        if any(_exists(session, mid) for mid in ids):
            return {"status": "unavailable", "key": row.key}
        # Genuinely gone (purged) — nothing left to settle; close it quietly.
        _close(row)
        session.commit()
        return {"status": "gone", "key": row.key}

    winner = _resolve_winner(text, first, second)
    if winner is None:
        return {
            "status": "ambiguous", "key": row.key,
            "options": [first.title, second.title],
        }
    loser = second if winner is first else first

    if winner.type == loser.type == MemoryType.DECISION.value:
        # Two decisions cannot both be current: the one that holds replaces
        # the other, which stays readable as history.
        from memee.engine.supersede import mark

        mark(session, winner, loser, actor="interview")

    soft_validate(winner)
    winner.last_validated_at = datetime.now(timezone.utc)
    winner.has_conflict = False
    soft_invalidate(loser)
    log_event(session, ACTION_VALIDATE, winner)
    log_event(session, ACTION_INVALIDATE, loser)

    _close(row, memory_id=winner.id)
    session.commit()
    return {"status": "settled", "key": row.key, "winner": winner.title,
            "memory_id": winner.id, "loser": loser.title, "loser_id": loser.id}


def _settle_still_true(session: Session, row: InterviewQuestion,
                       text: str) -> dict:
    """yes → soft validation, no → soft invalidation, anything else → ask again."""
    from memee.engine.confidence import soft_invalidate, soft_validate
    from memee.storage.audit import ACTION_INVALIDATE, ACTION_VALIDATE, log_event

    memory = _readable(session, row.memory_ref)
    if memory is None:
        if _exists(session, row.memory_ref):
            # Readable to somebody, not to us — never write across a brain.
            return {"status": "unavailable", "key": row.key}
        _close(row)
        session.commit()
        return {"status": "gone", "key": row.key}

    answer = (text or "").strip().lower().rstrip(".!")
    if answer in _YES:
        soft_validate(memory)
        memory.last_validated_at = datetime.now(timezone.utc)
        log_event(session, ACTION_VALIDATE, memory)
        verdict = "confirmed"
    elif answer in _NO:
        soft_invalidate(memory)
        log_event(session, ACTION_INVALIDATE, memory)
        verdict = "invalidated"
    else:
        return {"status": "ambiguous", "key": row.key,
                "options": ["yes", "no"]}

    _close(row, memory_id=memory.id)
    session.commit()
    return {"status": verdict, "key": row.key, "memory_id": memory.id,
            "title": memory.title}


def _settle_forget(session: Session, row: InterviewQuestion, text: str) -> dict:
    """forget → soft deprecate (reversible, never a purge); keep → silence the
    question for ``FORGET_KEEP_DAYS`` without touching confidence; later →
    snooze; anything else → ask again.

    A "keep" is a human saying "leave it", not "this is right": no
    validation, no α/β, no maturity change. The only trace is the answered row
    with ``until`` set — the kept marker :func:`_kept_until` reads.
    """
    from memee.engine.lifecycle import deprecate_memory

    memory = _readable(session, row.memory_ref)
    if memory is None:
        if _exists(session, row.memory_ref):
            return {"status": "unavailable", "key": row.key}
        _close(row)
        session.commit()
        return {"status": "gone", "key": row.key}

    answer_text = (text or "").strip().lower().rstrip(".!")
    if answer_text in _LATER:
        return snooze(session, row.key)
    if answer_text in _FORGET:
        _close(row, memory_id=memory.id)
        # Audit ``deprecate`` row + ``deprecated_reason`` + one commit for both
        # the memory and the question — deprecate_memory commits.
        deprecate_memory(session, memory, FORGET_REASON)
        return {"status": "forgotten", "key": row.key, "memory_id": memory.id,
                "title": memory.title}
    if answer_text in _KEEP:
        _close(row, memory_id=memory.id)
        row.until = datetime.now(timezone.utc) + timedelta(days=FORGET_KEEP_DAYS)
        session.commit()
        return {"status": "kept", "key": row.key, "memory_id": memory.id,
                "title": memory.title, "until": row.until}
    return {"status": "ambiguous", "key": row.key,
            "options": ["forget", "keep", "later"]}


def answer(session: Session, question_key: str, text: str) -> dict:
    """Record the answer to ``question_key``.

    Returns a verdict dict: ``recorded`` / ``merged`` (a theme became a
    decision), ``confirmed`` / ``invalidated`` (a still-true check),
    ``settled`` (a contradiction), ``rejected`` (the gate refused a thin
    answer — the question stays open), ``ambiguous`` (unparseable — the
    question stays open) or ``unknown`` (no such question).
    """
    row = _find(session, question_key)
    if row is None:
        return {"status": "unknown", "key": question_key}
    if row.status != STATUS_ASKED:
        return {"status": "closed", "key": row.key, "state": row.status}
    if not (text or "").strip():
        # Nothing was said. Not an answer, not an error — the question stays on
        # the table. (The CLI turns a bare Enter into a snooze before it ever
        # gets here; this is the API-level guard.)
        return {"status": "rejected", "key": row.key,
                "issues": ["empty answer — nothing to record"]}

    if row.kind == KIND_THEME:
        return _record_decision(session, row, text)
    if row.kind == KIND_CONTRADICTION:
        return _settle_contradiction(session, row, text)
    if row.kind == KIND_STILL_TRUE:
        return _settle_still_true(session, row, text)
    if row.kind == KIND_FORGET:
        return _settle_forget(session, row, text)
    return {"status": "unknown", "key": row.key}


def _by_id_or_key(session: Session, question_id: str) -> InterviewQuestion | None:
    """A row by its ``id`` (what a REST client holds) or its ``key`` (what the
    CLI shows) — this brain only, so an id from another brain is unknown."""
    ident = (question_id or "").strip()
    if not ident:
        return None
    for row in _rows(session):
        if row.id == ident:
            return row
    return _find(session, ident)


def answer_question(session: Session, question_id: str, answer_text: str) -> dict:
    """The one entry point a client needs: dismissals and answers alike.

    ``skip`` / ``never`` → :func:`skip`; blank / ``later`` → :func:`snooze`;
    anything else → :func:`answer` for the row's kind. ``question_id`` may be
    the row id or the key. Always returns ``{"status": ..., "id", "key"}``
    (``status="unknown"`` when nothing matches) and never raises for a bad
    answer — the question simply stays open.
    """
    row = _by_id_or_key(session, question_id)
    if row is None:
        return {"status": "unknown", "id": question_id, "key": question_id}
    given = (answer_text or "").strip()
    lowered = given.lower()
    if lowered in _SKIP:
        result = skip(session, row.key)
    elif not given or lowered in _LATER:
        result = snooze(session, row.key)
    else:
        result = answer(session, row.key, given)
    result.setdefault("id", row.id)
    result.setdefault("key", row.key)
    return result


def skip(session: Session, question_key: str) -> dict:
    """Never ask this exact question again. No confirmation, no cost."""
    row = _find(session, question_key)
    if row is None:
        return {"status": "unknown", "key": question_key}
    row.status = STATUS_SKIPPED
    session.commit()
    return {"status": "skipped", "key": row.key}


def snooze(session: Session, question_key: str,
           days: int = DEFAULT_SNOOZE_DAYS) -> dict:
    """Ask again in ``days``. The default for a bare Enter — "later" must be
    the cheapest possible answer."""
    row = _find(session, question_key)
    if row is None:
        return {"status": "unknown", "key": question_key}
    until = datetime.now(timezone.utc) + timedelta(days=max(1, int(days or 1)))
    row.status = STATUS_SNOOZED
    row.until = until
    session.commit()
    return {"status": "snoozed", "key": row.key, "until": until}


def reset_skips(session: Session, *, now: datetime | None = None) -> int:
    """Clear every permanent skip in this brain. Explicit only — a skip that
    expired on its own would make "never ask this again" a lie.

    A skip made *today* is reopened in place rather than deleted: deleting it
    would erase the ``asked_at`` the daily budget counts, so a reset would hand
    the operator a fresh question every time they ran it. Reopened means the
    same question comes back as the open one — no new slot spent. Skips from
    earlier days are deleted, so their questions can be minted fresh.
    """
    now = now or _now()
    start = _day_start(now)
    count = 0
    for row in _rows(session):
        if row.status != STATUS_SKIPPED:
            continue
        asked = _aware(row.asked_at)
        if asked is not None and asked >= start:
            row.status = STATUS_ASKED       # back on the table, same slot
        else:
            session.delete(row)
        count += 1
    session.commit()
    return count


# ── Reporting ─────────────────────────────────────────────────────────────


def state_report(session: Session) -> dict:
    """What the interview knows: the open question, today's budget, and the
    tally of what has been answered, skipped and snoozed."""
    now = _now()
    rows = _rows(session)
    open_row = _open_row(session)
    snoozed = [
        r for r in rows
        if r.status == STATUS_SNOOZED and (_aware(r.until) or now) > now
    ]
    kept = [r for r in rows if (_kept_until(r) or now) > now]
    return {
        "enabled": enabled() and not quiet(),
        "open": _as_dict(open_row, session) if open_row is not None else None,
        "asked_today": _asked_today(session, now=now),
        "max_per_day": max_per_day(),
        "answered": [r.key for r in rows if r.status == STATUS_ANSWERED],
        "skipped": [r.key for r in rows if r.status == STATUS_SKIPPED],
        "snoozed": [{"key": r.key, "until": r.until} for r in snoozed],
        # forget questions answered "keep": silent until ``until``.
        "kept": [{"key": r.key, "until": r.until} for r in kept],
    }


def format_question(q: dict) -> str:
    """The question as the terminal shows it — question, hint, and the three
    ways out, always visible so dismissing is never a guess."""
    lines = ["", f"  {q['question']}", ""]
    hint = q.get("hint")
    if hint:
        lines.append(f"  {hint}")
    lines.append("  Enter = later · `skip` = never ask this again")
    return "\n".join(lines)


def insight_line(session: Session, *, days: int = 7) -> str | None:
    """The single teaser line ``memee insight`` may print — opt-in only.

    ``None`` unless ``MEMEE_INTERVIEW=1``, and ``None`` on any failure: a brief
    must never fail, or get longer, because of a feature the operator did not
    ask for.
    """
    if not insight_line_enabled():
        return None
    try:
        q = next_question(session, days=days)
    except Exception as exc:  # pragma: no cover — the brief comes first
        logger.debug("interview line unavailable: %s", exc)
        return None
    if not q:
        return None
    return (
        f"One question for you: {q['question']} "
        "— answer with `memee interview`"
    )
