"""Implicit credit from outcomes — maturity forms from work, not from typing.

The finding this module answers
-------------------------------

A real brain: 33 memories, every one of them ``hypothesis``, zero canon.
Not because the knowledge was bad — because maturation needs *validations*,
and a validation only ever arrived when a human ran ``memee validate`` by
hand. Nobody does that. The loop was open at exactly the point where it had
to close by itself.

The signal that was already there
---------------------------------

Memee records what a briefing SHOWED (``telemetry.record_briefing_event`` →
a ``SearchEvent`` tagged ``BRIEFING_MARKER`` plus one
``SearchRankingSnapshot`` row per **task-routed** bullet). The Stop hook
already reviews the diff that followed. Put the two together: *the briefing
showed these memories, and then the work went well* — which is evidence the
memories were **used**, and nothing stronger. So that is what gets recorded:
an application, the same fact ``application_count`` has always held, and the
``hypothesis → tested`` rung that "it has been tried once" earns.

What this is careful NOT to do
------------------------------

**Implicit credit is usage evidence: it exercises a memory, it never vouches
for it.** That single sentence is the whole contract, and the 2026-09-02
adversarial audit is why it is stated so bluntly. The first cut of this
module called ``soft_validate``, which bumps the Beta posterior's α — and the
canon gate is an SPRT over α/β, *not* over ``validation_count``. A memory with
5 validations and 4 invalidations, correctly demoted to ``tested``, climbed
back to CANON after eleven implicit credits. A briefing followed by a green
test run is not eleven people saying "this is true".

So an implicit credit now touches exactly two columns — ``application_count``
(+1) and ``last_applied_at`` — and nothing else. α, β and
``confidence_score`` are left alone. Maturity is then re-evaluated *only for
a memory still at ``hypothesis``*, and the result is clamped at ``tested``:
``hypothesis → tested`` is the one transition being exercised can justify, so
a memory already at ``tested`` or above is not touched at all — this path
neither promotes it further nor demotes it.

The rest of the guards:

* **Success is conservative.** A task counts as successful only when the
  review found *no* anti-pattern violation AND something positive actually
  happened (a matched pattern validated, a commit landed, or tests passed).
  ``tests_passed=False`` is a hard no. Unsure → learn nothing. A *fix* commit
  (``feedback.FIX_COMMIT_RE`` — fix / revert / hotfix / regression /
  rollback) does not corroborate anything: "revert the bad advice" is the
  opposite of the memories the briefing showed being right.
* **Only the routed layer.** Layer 0 criticals, Layer 0.5 pinned policies and
  Layer 0.7 re-check candidates are shown on *every* briefing; being shown is
  not evidence they helped. Only ``✓``/non-critical-severity bullets are
  recorded as shown in the first place (``telemetry.routed_hashes``), and
  critical anti-patterns are re-checked here as a backstop.
* **Once per briefing, ever.** Every consumed ``SearchEvent`` is stamped with
  ``outcome_learned_at``; a Stop hook that fires twice for one session learns
  nothing the second time. Same guard shape as ``mark_event_accepted``'s
  ``first_accept``.
* **Once per memory per session.** The hooks fire *per turn*
  (UserPromptSubmit → brief, Stop → learn), so "at most N per invocation" was
  never a ceiling on a conversation. Before crediting, a memory that already
  carries a usage-credit audit row (``validate_implicit``, ``validate_cited``,
  ``usage_grounded`` or ``validate``) for this session key (or, with no
  session key, inside the window) is skipped.
* **No double counting.** A memory already credited in this session is
  skipped — whether the credit shows up as an ``accepted_memory_id`` on a
  search event or as a usage-credit row (``storage.audit.USAGE_CREDIT_ACTIONS``) in the audit
  trail. The audit trail is the load-bearing half: a ``memee cite --confirm``
  on a memory that a *briefing* surfaced never sets ``accepted_memory_id``,
  because ``reconcile_acceptance`` deliberately skips briefing events.
* **Bounded.** At most ``MEMEE_OUTCOME_MAX_PER_SESSION`` (default 5) memories
  per invocation.
* **Same conversation only.** With a session key, only that session's
  briefings are consumed — never the session-less ones another conversation
  left behind. Without one, the window (default 30 minutes) is the whole
  matching rule, which is why it is short.

Kill switches: ``MEMEE_OUTCOME_LEARNING=0``, plus the two this piggybacks on
— ``MEMEE_TELEMETRY=0`` (no briefing events are recorded at all) and
``MEMEE_USAGE_LEARNING=0`` (no usage feeds confidence anywhere).
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Iterable

from sqlalchemy.orm import Session

from memee.engine.telemetry import (
    BRIEFING_MARKER,
    _telemetry_enabled,
    _usage_learning_enabled,
)
from memee.storage.models import (
    MaturityLevel,
    Memory,
    SearchEvent,
    SearchRankingSnapshot,
)

logger = logging.getLogger(__name__)

#: Most memories one Stop may credit.
DEFAULT_MAX_PER_SESSION = 5
#: How far back a briefing may be and still belong to the task that just
#: finished. When no session id is exported this is the *whole* matching rule,
#: so it is deliberately short: 30 minutes of wall clock, not an afternoon.
#: Anything longer credits the previous conversation's memories to this one's
#: outcome — which the audit found happening by default, because no hook
#: exported a session id at all.
DEFAULT_WINDOW_MINUTES = 30
#: Never scan more than this many briefing events for one Stop.
MAX_EVENTS = 20

MAX_PER_SESSION_ENV = "MEMEE_OUTCOME_MAX_PER_SESSION"
WINDOW_ENV = "MEMEE_OUTCOME_WINDOW_MINUTES"
ENABLED_ENV = "MEMEE_OUTCOME_LEARNING"

#: The audit actor for an implicit validation, so ``memee audit`` shows at a
#: glance which validations a human asserted and which the loop inferred.
OUTCOME_ACTOR = "outcome"


def _outcome_learning_enabled() -> bool:
    """On by default; ``MEMEE_OUTCOME_LEARNING=0/off/false/no`` disables."""
    return os.environ.get(ENABLED_ENV, "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _int_env(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, "").strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def max_per_session() -> int:
    return _int_env(MAX_PER_SESSION_ENV, DEFAULT_MAX_PER_SESSION)


def window_minutes() -> int:
    return _int_env(WINDOW_ENV, DEFAULT_WINDOW_MINUTES)


#: Maturity rungs in order. ``deprecated`` is deliberately absent: it is not a
#: rung, it is an exit, and this path is not allowed to take it either.
_MATURITY_RANK: dict[str, int] = {
    MaturityLevel.HYPOTHESIS.value: 0,
    MaturityLevel.TESTED.value: 1,
    MaturityLevel.VALIDATED.value: 2,
    MaturityLevel.CANON.value: 3,
}
#: The highest rung implicit credit may ever produce.
IMPLICIT_MATURITY_CEILING = MaturityLevel.TESTED.value


def credit_usage(memory: Memory, now: datetime) -> None:
    """Record that a memory was *exercised* — usage evidence, never a vouch.

    Bumps ``application_count`` and ``last_applied_at``. It does **not**
    touch ``alpha`` / ``beta`` / ``confidence_score``: the canon gate is an
    SPRT over the Beta posterior, so nudging α from a hook that fires every
    turn is exactly how a demoted memory climbs back to canon without a
    single human saying it works (audit finding HIGH-1).

    Maturity is re-evaluated so that "it was applied once" registers as
    ``hypothesis → tested``, and the result is clamped at
    :data:`IMPLICIT_MATURITY_CEILING`. Since that promotion is the *only*
    transition this path may cause, a memory already at ``tested`` or above is
    not re-evaluated at all: promotion and demotion beyond ``tested`` belong to
    real cross-project evidence and to the nightly lifecycle pass, not to a
    Stop hook.
    """
    from memee.engine.confidence import evaluate_maturity

    memory.application_count = (memory.application_count or 0) + 1
    memory.last_applied_at = now

    prior = memory.maturity or MaturityLevel.HYPOTHESIS.value
    if prior != MaturityLevel.HYPOTHESIS.value:
        # ``hypothesis → tested`` is the only transition this path may cause,
        # so for anything already at or above ``tested`` there is nothing to
        # evaluate — and not evaluating means not touching the row at all
        # (``evaluate_maturity`` normalises legacy α/β on the way through).
        return

    evaluated = evaluate_maturity(memory)
    rank = _MATURITY_RANK.get(evaluated)
    if rank is None:
        # ``deprecated`` — the lifecycle's call to make, not a Stop hook's.
        return
    resolved = evaluated if rank <= _MATURITY_RANK[IMPLICIT_MATURITY_CEILING] else (
        IMPLICIT_MATURITY_CEILING
    )
    if _MATURITY_RANK[resolved] > 0:
        memory.maturity = resolved


def _is_fix_commit(commit_message: str) -> bool:
    """True when the commit message admits something was broken.

    Reuses ``feedback.FIX_COMMIT_RE`` — the same regex that decides whether a
    diff's unmatched hunks are worth minting — imported lazily because
    ``feedback`` imports this module back at Stop time.
    """
    text = (commit_message or "").strip()
    if not text:
        return False
    try:
        from memee.engine.feedback import FIX_COMMIT_RE

        return bool(FIX_COMMIT_RE.search(text))
    except Exception:  # pragma: no cover — a missing regex must not credit
        return True


def _is_always_shown(memory: Memory) -> bool:
    """Layer-0 population: a critical anti-pattern is pushed to every
    briefing regardless of the task, so a successful task says nothing about
    it. Backstop for :func:`telemetry.routed_hashes`, which already filters
    at record time — this catches rows whose severity changed since."""
    ap = getattr(memory, "anti_pattern", None)
    severity = (getattr(ap, "severity", "") or "").lower()
    return severity == "critical"


def _briefing_events(
    session: Session, session_key: str, cutoff: datetime
) -> list[SearchEvent]:
    """Unlearned briefing events belonging to the finished task.

    With a session key, **only** that session's briefings count. The old
    "fall back to the session-less events" branch was the audit's MEDIUM-2:
    since no hook exported a session id, every briefing event in the database
    was session-less, so a Stop that *did* know its session happily credited
    another conversation's — or another project's — memories with its own
    success.

    Without a key the window is the whole matching rule, which is why
    :data:`DEFAULT_WINDOW_MINUTES` is 30 rather than an afternoon.
    """
    base = session.query(SearchEvent).filter(
        SearchEvent.ranker_version == BRIEFING_MARKER,
        SearchEvent.outcome_learned_at.is_(None),
        SearchEvent.created_at >= cutoff,
    )
    base = base.filter(
        SearchEvent.session_id == session_key
        if session_key
        else SearchEvent.session_id.is_(None)
    )
    return (
        base.order_by(SearchEvent.created_at.desc()).limit(MAX_EVENTS).all()
    )


def _cited_memory_ids(
    session: Session, session_key: str, cutoff: datetime
) -> set[str]:
    """Memories already credited by an explicit acceptance in this window.

    ``search_feedback`` routes through ``mark_event_accepted``, which already
    soft-validated them. Crediting them again here would be the same evidence
    counted twice.

    This covers only the acceptances that landed on a *search* event. The
    audit trail (:func:`_audit_credited_ids`) covers the rest, and is the
    half that matters for a briefing-sourced citation.
    """
    q = session.query(SearchEvent.accepted_memory_id).filter(
        SearchEvent.accepted_memory_id.isnot(None),
        SearchEvent.created_at >= cutoff,
    )
    if session_key:
        from sqlalchemy import or_

        q = q.filter(
            or_(
                SearchEvent.session_id == session_key,
                SearchEvent.session_id.is_(None),
            )
        )
    return {row[0] for row in q.all() if row[0]}


def _audit_credited_ids(
    session: Session, session_key: str, cutoff: datetime
) -> set[str]:
    """Memories the audit trail says were already credited in this session.

    Two findings share this query:

    * **MEDIUM-1** — ``memee cite --confirm`` on a memory that a *briefing*
      surfaced never sets ``accepted_memory_id`` (``reconcile_acceptance``
      skips briefing events on purpose), so the acceptance-based exclusion
      missed it and the memory was credited twice. The audit row is the
      record that survives that gap.
    * **HIGH-2** — the hooks fire once per *turn* (UserPromptSubmit → brief,
      Stop → learn), so a per-invocation cap is no cap at all on a
      conversation: one memory was credited ten times in one chat. A
      ``validate_implicit`` row for this session means this loop has already
      had its say.

    Scope is the session key when one exists (a conversation is the unit),
    the time window when it does not.
    """
    from memee.storage.audit import USAGE_CREDIT_ACTIONS, memories_with_action

    # Every usage verb — explicit ``validate``, the blanket
    # ``validate_implicit``, and the proven-use ``validate_cited`` /
    # ``usage_grounded`` (which used to be logged as the first two).
    actions = USAGE_CREDIT_ACTIONS
    if not session_key:
        # No session id anywhere: the window is the only scope there is.
        return memories_with_action(session, actions, since=cutoff)
    # This conversation's own credits, however long it has been running …
    ids = memories_with_action(session, actions, actor_session=session_key)
    # … plus the recent credits nobody signed. ``memee cite --confirm`` runs
    # in whatever process the agent used, which need not know a session id;
    # an unattributed credit inside the window is still a credit, and the
    # conservative direction here is to skip.
    ids |= memories_with_action(
        session, actions, actor_session="", since=cutoff
    )
    return ids


def learn_from_outcome(
    session: Session,
    *,
    session_id: str | None,
    success: bool,
    project_path: str | None = None,
    commit_landed: bool = False,
    commit_message: str = "",
    tests_passed: bool | None = None,
    patterns_followed: int = 0,
    exclude_memory_ids: Iterable[str] = (),
    model_name: str | None = None,
) -> dict:
    """Turn "the briefing showed X and the task went well" into evidence.

    Returns a receipt::

        {"learned": 2, "memories": [id, …], "titles": [str, …],
         "events": 1, "reason": ""}

    ``reason`` names why nothing was learned (``disabled``, ``not-success``,
    ``no-briefing``, ``nothing-eligible``) so the Stop receipt and the tests
    can distinguish "declined" from "found nothing".

    ``commit_message``, when the task ended in a commit, decides whether that
    commit corroborates anything: a fix/revert/hotfix/regression message does
    not (audit MEDIUM-3).

    ``project_path`` is accepted for provenance symmetry with the rest of the
    feedback path and is currently advisory: a briefing event carries the
    session, not the project, so matching is by session id (or, failing that,
    by time window). It is the hook for per-project scoping if briefing events
    ever learn which project they were rendered for.

    Never raises: this runs inside the Stop hook, behind the review that
    already succeeded. A failure here loses a nudge, not a session.
    """
    receipt: dict = {
        "learned": 0, "memories": [], "titles": [], "events": 0, "reason": "",
    }

    if not (
        _outcome_learning_enabled()
        and _telemetry_enabled()
        and _usage_learning_enabled()
    ):
        receipt["reason"] = "disabled"
        return receipt

    # ── Was this a success? Conservatively. ──
    #
    # ``success`` is the caller's verdict (no anti-pattern violation, task
    # outcome success). On its own that is only the *absence* of bad news —
    # an empty session with no violations would qualify. So require at least
    # one positive signal that work actually landed.
    if not success or tests_passed is False:
        receipt["reason"] = "not-success"
        return receipt
    # A *fix* commit is not corroboration (audit MEDIUM-3). "fix: revert the
    # bad advice" landed a commit, and under the old rule that commit credited
    # every memory the briefing had shown — including the advice being
    # reverted. Same regex the minting path uses, imported rather than
    # re-spelled so the two can never drift apart.
    if commit_landed and _is_fix_commit(commit_message):
        commit_landed = False
    # Behavioural evidence (engine/behavioral.py) is stricter than usage
    # credit: only a landed non-fix commit or a green test run corroborates.
    # ``patterns_followed`` is a keyword match in the diff — it exercises a
    # memory, it does not show the work held up.
    strong = bool(commit_landed) or tests_passed is True
    corroborated = strong or int(patterns_followed or 0) > 0
    if not corroborated:
        receipt["reason"] = "not-success"
        return receipt

    try:
        from memee.storage.audit import ACTION_VALIDATE_IMPLICIT, log_event
        from memee.storage.brains import active_brain
        from memee.storage.staging import active_memories

        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(minutes=window_minutes())
        session_key = (session_id or "").strip()[:255]

        events = _briefing_events(session, session_key, cutoff)
        if not events:
            receipt["reason"] = "no-briefing"
            return receipt
        receipt["events"] = len(events)

        # Candidate ids in the order they were shown, newest briefing first.
        event_ids = [e.id for e in events]
        snaps = (
            session.query(
                SearchRankingSnapshot.event_id,
                SearchRankingSnapshot.memory_id,
                SearchRankingSnapshot.rank,
            )
            .filter(SearchRankingSnapshot.event_id.in_(event_ids))
            .all()
        )
        order = {eid: i for i, eid in enumerate(event_ids)}
        snaps.sort(key=lambda r: (order.get(r[0], 999), r[2] or 0))

        excluded = {m for m in (exclude_memory_ids or ()) if m}
        excluded |= _cited_memory_ids(session, session_key, cutoff)
        # Anything the audit trail already credited this session: an explicit
        # ``validate`` (MEDIUM-1 — a briefing-sourced ``memee cite --confirm``
        # leaves no ``accepted_memory_id``) or an earlier ``validate_implicit``
        # from this same loop (HIGH-2 — the hooks fire every turn).
        excluded |= _audit_credited_ids(session, session_key, cutoff)

        candidate_ids: list[str] = []
        seen: set[str] = set()
        for _eid, mid, _rank in snaps:
            if not mid or mid in seen or mid in excluded:
                continue
            seen.add(mid)
            candidate_ids.append(mid)

        learned: list[Memory] = []
        # LOW-1: whether the active brain could read *any* of the candidates.
        # Stamping the events consumed when it could not starves the brain
        # that owns them — the events would be burned by a Stop in a brain
        # that was never allowed to see the memories in the first place.
        in_brain_hit = True
        if candidate_ids:
            # Brain- and staging-scoped: implicit learning must never touch a
            # row the active brain cannot even read.
            rows = active_brain(
                active_memories(
                    session.query(Memory).filter(Memory.id.in_(candidate_ids))
                )
            ).all()
            in_brain_hit = bool(rows)
            by_id = {m.id: m for m in rows}
            cap = max_per_session()
            for mid in candidate_ids:
                if len(learned) >= cap:
                    break
                mem = by_id.get(mid)
                if mem is None or mem.deprecated_at is not None:
                    continue
                if _is_always_shown(mem):
                    continue
                learned.append(mem)

        for mem in learned:
            # "Exercised in the real world" is what `tested` asserts, and a
            # briefing that preceded successful work is exactly that — and
            # exactly that much. ``credit_usage`` moves application_count and
            # the maturity rung only; confidence and the Beta posterior are
            # not this signal's to touch (audit HIGH-1).
            credit_usage(mem, now)
            log_event(
                session,
                ACTION_VALIDATE_IMPLICIT,
                mem,
                actor_agent=OUTCOME_ACTOR,
                actor_session=session_key,
            )

        # Fractional behavioural evidence on top of the usage credit. The
        # same memories, the same corroborated session — but a strictly
        # separate, capped, ledgered channel (see ``engine/behavioral.py``).
        # Only the memories credited as *used* just above are eligible, so
        # every session-level exclusion above applies here too.
        behavioural = 0
        if strong:
            from memee.engine import behavioral

            if behavioral.behavioral_enabled():
                behavioral.mark_session_corroborated(session, session_key)
                pkey = behavioral.project_key(session, project_path)
                behavioural = len(behavioral.support_many(
                    session, learned, source=behavioral.SOURCE_OUTCOME,
                    project_key_=pkey, session_key=session_key,
                    model_name=model_name,
                ))
        receipt["behavioral"] = behavioural

        # Mark every consumed event, learned-from or not: the cap and the
        # exclusions are decisions about this session, and re-running the
        # Stop hook must not revisit them. The one exception is LOW-1 — if
        # the active brain could not read a single candidate, this Stop had
        # no business consuming the events at all.
        if in_brain_hit:
            for ev in events:
                ev.outcome_learned_at = now

        session.commit()

        receipt["learned"] = len(learned)
        receipt["memories"] = [m.id for m in learned]
        receipt["titles"] = [m.title for m in learned]
        if not learned:
            receipt["reason"] = "nothing-eligible"
        return receipt
    except Exception as e:  # pragma: no cover — a nudge is never worth a hook
        logger.debug("outcome: implicit learning failed: %s", e)
        try:
            session.rollback()
        except Exception:
            pass
        receipt["reason"] = "error"
        return receipt


def format_receipt(receipt: dict | None) -> str:
    """One line for the Stop hook, or ``""`` when there is nothing to say."""
    if not receipt or not receipt.get("learned"):
        return ""
    n = receipt["learned"]
    noun = "memory" if n == 1 else "memories"
    return (
        f"Memee outcome: {n} shown {noun} credited as applied "
        f"(usage, not validation)."
    )
