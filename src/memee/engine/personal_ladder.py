"""Personal-edition maturity rungs — breadth in time and independent sessions.

Why this exists
---------------

The org ladder (``confidence.evaluate_maturity``) wants ``validated`` at
confidence 0.7 across 3 projects and ``canon`` at an SPRT pass on explicit
evidence, 5 projects and (for LLM-written memories) two model families. On a
single-user brain — one person, one or two model families, explicit
``memee validate`` almost never typed — none of that is reachable: the live
brain after months showed 943 hypotheses, 97 tested, 0 validated, 0 canon.
What *is* reachable for one person is time: a rule followed successfully across
many independent sessions over weeks, with nothing against it, is as
established as a single-user brain can make it.

This module adds that second way up. It only ever *adds* a promotion the org
ladder did not give, it runs only in the personal edition, and every threshold
is in ``config.py`` (``MEMEE_PERSONAL_*``). Pro keeps exactly the org ladder.

The rungs
---------

``validated`` (personal) — all of:

* posterior mean >= ``personal_validated_min_confidence``;
* >= ``personal_validated_min_sessions`` independent supporting sessions on
  >= ``personal_validated_min_days`` distinct UTC days, first-to-last span
  >= ``personal_validated_min_span_days``. A session is a behavioural-ledger
  support row's session key (rows without one count once per project per
  day), or one explicit ``MemoryValidation(validated=True)``;
* **uncontradicted**: no hard invalidation, no ``MemoryValidation`` with
  ``validated=False``, no behavioural contra row, no audit ``invalidate``
  (interview "no", contradiction loser), no ``has_conflict``, not contested;
* LLM-written memories: the session path lifts the quarantine unless
  ``personal_validated_lifts_llm_quarantine`` is off.

A memory whose support all comes from one project reaches ``validated`` *for
that project*: maturity says how well established it is, ``engine.scope`` says
where it applies, and the persona / canon read the latter.

``canon`` (personal) — validated (personal) plus all of:

* >= ``personal_canon_min_sessions`` (6) failure-free sessions — the SPRT
  bound at the canon error rates, counted in trials rather than in the
  fractional weights behavioural evidence moves α by;
* support from >= ``personal_canon_min_projects`` (2) distinct projects, and
  the memory is structurally cross-project (``scope.memory_scope``);
* >= ``personal_canon_min_human_confirmations`` (2) human confirmations on
  distinct days: a ``memee validate`` from the CLI (marked
  ``context.human``) or an answered interview question (still-true "yes",
  contradiction winner). Model-judged evidence — routed-and-corroborated
  sessions, an agent's ``memory_validate`` — never suffices on its own;
* span >= ``personal_canon_min_span_days`` (30).

Canon stays falsifiable: every condition is re-checked whenever maturity is
re-evaluated (nightly lifecycle, each validation), so one invalidation, contra
row or conflict flag drops it, and the SPRT deprecation path of
``evaluate_maturity`` still runs first.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from memee import config
from memee.storage.models import MaturityLevel, Memory

logger = logging.getLogger(__name__)

#: Marker the CLI's ``memee validate`` writes into ``MemoryValidation.context``.
HUMAN_CONTEXT_KEY = "human"


@dataclass
class PersonalEvidence:
    sessions: set = field(default_factory=set)
    days: set = field(default_factory=set)
    projects: set = field(default_factory=set)
    human_days: set = field(default_factory=set)
    contradicted: bool = False

    @property
    def span_days(self) -> int:
        if not self.days:
            return 0
        ds = sorted(self.days)
        return (ds[-1] - ds[0]).days


def _session_of(memory: Memory):
    try:
        from sqlalchemy import inspect as _inspect

        return _inspect(memory).session
    except Exception:
        return None


def _as_date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def gather(memory: Memory) -> PersonalEvidence | None:
    """Read every evidence source for ``memory``. ``None`` = could not tell
    (no session, read failure) — callers treat that as "do not promote"."""
    from memee.engine.behavioral import (
        POLARITY_CONTRA,
        POLARITY_SUPPORT,
        is_contested,
    )
    from memee.storage.models import BehavioralEvidence, MemoryValidation

    session = _session_of(memory)
    if session is None or not getattr(memory, "id", None):
        return None
    ev = PersonalEvidence()
    if (
        (memory.invalidation_count or 0) > 0
        or memory.has_conflict
        or is_contested(memory)
    ):
        ev.contradicted = True
        return ev
    try:
        with session.no_autoflush:
            rows = (
                session.query(
                    BehavioralEvidence.polarity,
                    BehavioralEvidence.project_key,
                    BehavioralEvidence.session_key,
                    BehavioralEvidence.day,
                )
                .filter(BehavioralEvidence.memory_id == memory.id)
                .all()
            )
            vals = (
                session.query(
                    MemoryValidation.id,
                    MemoryValidation.validated,
                    MemoryValidation.project_id,
                    MemoryValidation.validator_model,
                    MemoryValidation.context,
                    MemoryValidation.created_at,
                )
                .filter(MemoryValidation.memory_id == memory.id)
                .all()
            )
            # ``memee validate`` adds its row and re-evaluates in the same
            # transaction; under no_autoflush the query cannot see it yet.
            seen = {v[0] for v in vals}
            for obj in list(session.new):
                if (
                    isinstance(obj, MemoryValidation)
                    and obj.memory_id == memory.id
                    and obj.id not in seen
                ):
                    vals.append((
                        obj.id or f"new:{id(obj)}", obj.validated, obj.project_id,
                        obj.validator_model, obj.context,
                        obj.created_at or datetime.now(timezone.utc),
                    ))
            invalidated = _audit_invalidated(session, memory.id)
            interview_days = _interview_confirmation_days(session, memory.id)
    except Exception as exc:
        if "no such table" not in str(exc).lower():
            logger.debug("personal_ladder: evidence read failed: %s", exc)
            return None
        rows, vals, invalidated, interview_days = [], [], False, set()

    if invalidated:
        ev.contradicted = True
        return ev
    for polarity, pkey, skey, day in rows:
        if polarity == POLARITY_CONTRA:
            ev.contradicted = True
            return ev
        if polarity != POLARITY_SUPPORT:
            continue
        d = _as_date(day)
        if d is None:
            continue
        ev.sessions.add(f"s:{skey}" if skey else f"p:{pkey or ''}:{d}")
        ev.days.add(d)
        if pkey:
            ev.projects.add(pkey)
    for vid, validated, pid, _model, ctx, created in vals:
        if not validated:
            ev.contradicted = True
            return ev
        d = _as_date(created)
        if d is None:
            continue
        ev.sessions.add(f"v:{vid}")
        ev.days.add(d)
        if pid:
            ev.projects.add(pid)
        if isinstance(ctx, dict) and ctx.get(HUMAN_CONTEXT_KEY) is True:
            ev.human_days.add(d)
    ev.projects.update(p for p in (memory.validated_project_ids or []) if p)
    ev.human_days |= interview_days
    return ev


def _audit_invalidated(session, memory_id: str) -> bool:
    from memee.storage.audit import ACTION_INVALIDATE, AuditEvent

    return (
        session.query(AuditEvent.id)
        .filter(
            AuditEvent.memory_id == memory_id,
            AuditEvent.action == ACTION_INVALIDATE,
        )
        .first()
        is not None
    )


def _interview_confirmation_days(session, memory_id: str) -> set:
    """Days on which the operator answered a still-true / contradiction
    question in this memory's favour. A "no" also closes the row onto the
    memory, but it logs an ``invalidate`` audit row, which ``gather`` treats
    as a contradiction before these days are ever counted."""
    from memee.engine.interview import (
        KIND_CONTRADICTION,
        KIND_STILL_TRUE,
        STATUS_ANSWERED,
    )
    from memee.storage.models import InterviewQuestion

    out: set = set()
    for (answered_at,) in (
        session.query(InterviewQuestion.answered_at)
        .filter(
            InterviewQuestion.answered_memory_id == memory_id,
            InterviewQuestion.status == STATUS_ANSWERED,
            InterviewQuestion.kind.in_([KIND_STILL_TRUE, KIND_CONTRADICTION]),
        )
        .all()
    ):
        d = _as_date(answered_at)
        if d is not None:
            out.add(d)
    return out


def _is_personal(memory: Memory) -> bool:
    from memee.edition import PERSONAL, current_edition

    return current_edition(_session_of(memory)) == PERSONAL


def _min_canon_sessions() -> int:
    """Configured floor, never below the SPRT failure-free bound."""
    from memee.engine import confidence as C

    sprt = math.ceil(C._SPRT_UPPER / C._SPRT_LOG_RATIO_VAL)
    return max(int(config.settings.personal_canon_min_sessions), sprt)


def validated_ok(memory: Memory, c: float, ev: PersonalEvidence) -> bool:
    s = config.settings
    if ev.contradicted or c < s.personal_validated_min_confidence:
        return False
    if (
        len(ev.sessions) < s.personal_validated_min_sessions
        or len(ev.days) < s.personal_validated_min_days
        or ev.span_days < s.personal_validated_min_span_days
    ):
        return False
    if memory.source_type == "llm" and not s.personal_validated_lifts_llm_quarantine:
        return (memory.model_count or 0) >= 2 or len(ev.projects) >= 2
    return True


def canon_ok(memory: Memory, c: float, ev: PersonalEvidence) -> bool:
    s = config.settings
    if not validated_ok(memory, c, ev):
        return False
    if (
        len(ev.sessions) < _min_canon_sessions()
        or len(ev.projects) < s.personal_canon_min_projects
        or len(ev.human_days) < s.personal_canon_min_human_confirmations
        or ev.span_days < s.personal_canon_min_span_days
    ):
        return False
    session = _session_of(memory)
    if session is None:
        return False
    from memee.engine.scope import SCOPE_CROSS, memory_scope, registered_project_names

    return memory_scope(memory, registered_project_names(session)) == SCOPE_CROSS


def personal_rung(memory: Memory, c: float) -> str | None:
    """``canon`` / ``validated`` when the personal ladder grants it, else
    ``None``. Cheap pre-checks first; reads the DB only when they pass."""
    s = config.settings
    if c < s.personal_validated_min_confidence:
        return None
    if memory.deprecated_at or memory.has_conflict:
        return None
    if (memory.invalidation_count or 0) > 0:
        return None
    if (memory.status or "active") != "active":
        return None
    if _session_of(memory) is None or not getattr(memory, "id", None):
        return None
    try:
        if not _is_personal(memory):
            return None
        ev = gather(memory)
        if ev is None:
            return None
        if canon_ok(memory, c, ev):
            return MaturityLevel.CANON.value
        if validated_ok(memory, c, ev):
            return MaturityLevel.VALIDATED.value
    except Exception as exc:  # pragma: no cover - fail toward no promotion
        logger.debug("personal_ladder: evaluation failed: %s", exc)
    return None
