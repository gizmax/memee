"""Behavioural evidence — honest, conservative movement of the Beta posterior.

The finding this module answers
-------------------------------

A live brain after a month: 841 hypothesis, 71 tested, 0 validated, 0 canon,
0 invalidations ever. Implicit credit (``engine/outcome.py``, the transcript's
tool-grounded usage) deliberately touches only ``application_count`` and caps
at ``tested`` — the 2026-09-02 audit showed what happens otherwise: eleven
implicit credits lifted a memory with 5 validations and 4 invalidations back
to canon. Explicit validations (α) never arrive because nobody types
``memee validate``. So nothing could mature, and — worse — nothing could ever
be *falsified*: the loop only had a positive, usage-only channel.

This module is the second channel: real, but *fractional and fenced* evidence
that can move α and β. It is a different species from implicit usage credit
(which stays exactly as it was) and it never pretends to be an explicit
validation.

Positive evidence
-----------------

A memory that was *used* (shown by the routed layer, or looked up and then
cited/quoted in the transcript) in a session whose outcome was **corroborated**
(a non-fix commit landed, or tests passed) earns ``α += w`` with
``w = MEMEE_BEHAVIORAL_SUPPORT_WEIGHT`` (default 0.3), multiplied by the same
bonus rules ``confidence.update_confidence`` uses: ×``cross_project_bonus``
the first time a new project supports the memory, ×``diminishing_factor ** n``
for the n-th repeat in the same project, ×``cross_model_bonus`` the first time
a new model family does. ``validation_count`` / ``project_count`` /
``last_validated_at`` are never touched — they are the explicit gates.

Negative evidence
-----------------

* **Fix/revert commit** touching the same area: a memory shown in a session
  that ended with a fix/revert commit, where the memory's own vocabulary
  (title + tags) overlaps the commit message and changed file paths in at
  least :data:`MIN_AREA_OVERLAP` informative terms. ``β += 0.3``.
* **User correction** right after the agent applied the memory: the user turn
  that immediately follows an assistant turn which cited the memory
  (``[mem:xxxx]``) or quoted its title, and which reads as a correction.
  ``β += 0.5``.
* **Conflict loser**: a memory flagged ``has_conflict`` whose ``contradicts``
  counterparty has been validated/canon (and is itself unflagged). ``β += 0.4``,
  once per pair, ever.

The guards (every one has a test)
---------------------------------

* **Once per memory per project per day, per polarity**, and a **daily weight
  cap** per memory per polarity (:data:`DEFAULT_DAILY_CAP`).
* **Implicit cap relative to explicit evidence**: total behavioural support
  may not exceed ``IMPLICIT_BASE_CAP + EXPLICIT_RATIO × explicit α-evidence``.
  Explicit α-evidence is ``α − 1 − behavioural support``. Once that cap
  binds, a further corroborated use is still booked, at weight 0: it counts
  toward session/day breadth, never toward α (and logs no audit row).
* **Contested memories get no behavioural support.** A memory with a hard
  invalidation whose explicit α-evidence is below ``3×`` its explicit
  β-evidence is contested; behavioural support neither lands nor counts toward
  breadth. This is the audit-hole regression: a 5-validated/4-invalidated
  memory cannot be resurrected by usage, however many sessions use it.
* **Contra evidence cannot kill on its own**: total behavioural β is capped
  (:data:`CONTRA_CAP`) below every deprecation threshold, so an inferred
  signal can demote a rung and lower rank, never retire a memory.
* **Never above ``validated`` from behaviour.** This path clamps at validated.
  Canon additionally requires *explicit* confirmation: ``evaluate_maturity``
  evaluates the SPRT canon gate on α with the behavioural share removed, and
  requires at least one unit of explicit α-evidence. (Canon also still needs
  ``project_count >= canon_min_projects``, which only explicit validation
  advances.)
* **Breadth for ``validated``**: ``evaluate_maturity`` accepts behavioural
  breadth in place of ``project_count >= validated_min_projects`` only when
  supporting evidence spans >= :data:`MIN_PROJECTS` distinct projects, or
  >= :data:`MIN_SESSION_DAYS` distinct sessions on distinct days. A
  sessions-only breadth never lifts the LLM-source quarantine; that needs two
  distinct projects or two model families, as everywhere else.
* **Audit-logged** with their own verbs (``validate_behavioral`` /
  ``invalidate_behavioral``), never ``validate``.
* **Kill switch**: ``MEMEE_BEHAVIORAL_EVIDENCE=0``. The callers' own switches
  (``MEMEE_OUTCOME_LEARNING``, ``MEMEE_TELEMETRY``, ``MEMEE_USAGE_LEARNING``)
  apply as well.

Everything here is best-effort and never raises into a hook.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable

from sqlalchemy import func
from sqlalchemy.orm import Session

from memee import config
from memee.storage.models import (
    BehavioralEvidence,
    MaturityLevel,
    Memory,
    MemoryConnection,
)

logger = logging.getLogger(__name__)

ENABLED_ENV = "MEMEE_BEHAVIORAL_EVIDENCE"

POLARITY_SUPPORT = "support"
POLARITY_CONTRA = "contra"

SOURCE_OUTCOME = "outcome"            # routed briefing + corroborated session
SOURCE_TOOL_GROUNDED = "tool_grounded"  # looked up, cited, corroborated session
SOURCE_FIX_COMMIT = "fix_commit"
SOURCE_CORRECTION = "correction"
SOURCE_CONFLICT_LOSS = "conflict_loss"
#: The session-LLM usage judge (engine/usage_judge.py) read the finished
#: transcript and found, with a verified verbatim quote, that the agent acted
#: on the memory (support) or that the session showed it wrong (contra).
SOURCE_JUDGED_USE = "judged_use"
SOURCE_JUDGED_CONTRA = "judged_contra"

#: α added for one use in a corroborated session (before bonuses).
DEFAULT_SUPPORT_WEIGHT = 0.3
#: β added per contrary-outcome source (before bonuses).
CONTRA_WEIGHTS: dict[str, float] = {
    SOURCE_FIX_COMMIT: 0.3,
    SOURCE_CORRECTION: 0.5,
    SOURCE_CONFLICT_LOSS: 0.4,
    # An LLM's reading of the transcript, quote-checked but still inferred:
    # no heavier than a fix commit, lighter than a correction the regex saw.
    SOURCE_JUDGED_CONTRA: 0.3,
}
#: Most weight one memory may take per polarity per UTC day.
DEFAULT_DAILY_CAP = 0.75
#: Implicit support ≤ BASE + RATIO × explicit α-evidence.
IMPLICIT_BASE_CAP = 2.0
EXPLICIT_RATIO = 0.5
#: Total behavioural β per memory. Strictly below every deprecation threshold
#: (SPRT lower boundary needs ~2.45 units of β on a fresh posterior; the
#: confidence floor needs β > 4α), so inferred evidence alone never retires.
CONTRA_CAP = 1.5
#: Breadth required (besides confidence) to reach ``validated`` by behaviour.
MIN_PROJECTS = 3
MIN_SESSION_DAYS = 5
#: Shared informative terms between a memory and a fix commit's area.
MIN_AREA_OVERLAP = 3
#: Shared informative terms between a memory shown to the session and the
#: assistant turn a user then corrected, for the memory to count as "applied"
#: when the turn carries no explicit citation. Agents almost never cite
#: (7 cited turns in 475 real transcripts), so citation alone leaves the
#: correction channel dead; vocabulary overlap is the honest fallback.
MIN_APPLIED_OVERLAP = 3
#: Anything lighter than this is not worth a row.
_MIN_WEIGHT = 0.05
#: How far back a keyed session's briefings are searched for a fix commit.
SESSION_HOURS = 12

_RANK = {
    MaturityLevel.HYPOTHESIS.value: 0,
    MaturityLevel.TESTED.value: 1,
    MaturityLevel.VALIDATED.value: 2,
    MaturityLevel.CANON.value: 3,
}
#: The highest rung behavioural evidence may produce.
CEILING = MaturityLevel.VALIDATED.value


def _float_env(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, "").strip())
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


def _int_env(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, "").strip())
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


def behavioral_enabled() -> bool:
    """On by default; ``MEMEE_BEHAVIORAL_EVIDENCE=0/off/false/no`` disables."""
    return os.environ.get(ENABLED_ENV, "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def support_weight() -> float:
    return _float_env("MEMEE_BEHAVIORAL_SUPPORT_WEIGHT", DEFAULT_SUPPORT_WEIGHT)


def daily_cap() -> float:
    return _float_env("MEMEE_BEHAVIORAL_DAILY_CAP", DEFAULT_DAILY_CAP)


def min_projects() -> int:
    return _int_env("MEMEE_BEHAVIORAL_MIN_PROJECTS", MIN_PROJECTS)


def min_session_days() -> int:
    return _int_env("MEMEE_BEHAVIORAL_MIN_SESSION_DAYS", MIN_SESSION_DAYS)


# ── Ledger reads ──────────────────────────────────────────────────────────


def _session_of(memory: Memory):
    try:
        from sqlalchemy import inspect as _inspect

        return _inspect(memory).session
    except Exception:
        return None


def _ledger_sum(session: Session, memory_id: str, polarity: str) -> float:
    with session.no_autoflush:
        total = (
            session.query(func.coalesce(func.sum(BehavioralEvidence.weight), 0.0))
            .filter(
                BehavioralEvidence.memory_id == memory_id,
                BehavioralEvidence.polarity == polarity,
            )
            .scalar()
        )
    return float(total or 0.0)


def implicit_total(memory: Memory, polarity: str = POLARITY_SUPPORT) -> float:
    """Behavioural weight already booked for ``memory`` (0 when unknowable).

    A missing table (legacy DB not yet migrated) reads as 0. Any other
    failure reads as ``inf`` — callers use this to *deny* canon and to cap
    further evidence, so "could not tell" must lean conservative.
    """
    session = _session_of(memory)
    if session is None or not getattr(memory, "id", None):
        return 0.0
    try:
        return _ledger_sum(session, memory.id, polarity)
    except Exception as exc:
        if "no such table" in str(exc).lower():
            return 0.0
        logger.debug("behavioral: ledger read failed: %s", exc)
        return float("inf")


def explicit_alpha_evidence(memory: Memory) -> float:
    """α-evidence that is *not* behavioural: ``α − 1 − behavioural support``."""
    alpha = max(0.0, float(memory.alpha or 1.0) - 1.0)
    return max(0.0, alpha - implicit_total(memory, POLARITY_SUPPORT))


def explicit_beta_evidence(memory: Memory) -> float:
    beta = max(0.0, float(memory.beta or 1.0) - 1.0)
    return max(0.0, beta - implicit_total(memory, POLARITY_CONTRA))


def is_contested(memory: Memory) -> bool:
    """A hard invalidation is on record and explicit support does not clearly
    outweigh it (3×). Behavioural support never lands on such a memory — the
    2026-09-02 audit hole."""
    if (memory.invalidation_count or 0) < 1:
        return False
    return explicit_alpha_evidence(memory) < 3.0 * explicit_beta_evidence(memory)


@dataclass
class Breadth:
    projects: set = field(default_factory=set)
    sessions: set = field(default_factory=set)
    days: set = field(default_factory=set)


def _breadth(memory: Memory) -> Breadth:
    b = Breadth()
    b.projects.update(memory.validated_project_ids or [])
    session = _session_of(memory)
    if session is None or not getattr(memory, "id", None):
        return b
    try:
        with session.no_autoflush:
            rows = (
                session.query(
                    BehavioralEvidence.project_key,
                    BehavioralEvidence.session_key,
                    BehavioralEvidence.day,
                )
                .filter(
                    BehavioralEvidence.memory_id == memory.id,
                    BehavioralEvidence.polarity == POLARITY_SUPPORT,
                    # Weight-0 breadth-only rows feed the personal ladder
                    # (engine/personal_ladder.py); the org rule keeps
                    # counting only sessions that moved α, as before.
                    BehavioralEvidence.weight > 0,
                )
                .all()
            )
    except Exception:
        return b
    for pk, sk, day in rows:
        if pk:
            b.projects.add(pk)
        if sk:
            b.sessions.add(sk)
            b.days.add(day)
    return b


def validated_breadth(memory: Memory) -> tuple[bool, int]:
    """``(ok, distinct_projects)`` — does behavioural breadth substitute for
    ``project_count >= validated_min_projects``?

    ``ok`` needs supporting evidence from >= N distinct projects, or from >= M
    distinct sessions on >= M distinct days; never for a contested memory.
    ``distinct_projects`` feeds the LLM-source quarantine (>= 2 lifts it).
    """
    # Not behind the kill switch: this reads evidence already on the books,
    # and switching collection off must not silently demote what it earned.
    if is_contested(memory):
        return False, 0
    b = _breadth(memory)
    n_proj = len(b.projects)
    m = min_session_days()
    ok = n_proj >= min_projects() or (len(b.sessions) >= m and len(b.days) >= m)
    return ok, n_proj


# ── Canon needs explicit evidence ─────────────────────────────────────────


def canon_evidence_ok(memory: Memory) -> bool:
    """Canon may not rest on behavioural α.

    Requires at least one unit of explicit α-evidence and that the statistical
    canon gate (SPRT, or the legacy confidence/validation gate) still holds
    with the behavioural share of α removed.
    """
    from memee.engine import confidence as C

    implicit = implicit_total(memory, POLARITY_SUPPORT)
    if implicit == 0.0:
        return True
    if implicit == float("inf"):
        return False
    explicit_alpha = max(0.0, float(memory.alpha or 1.0) - 1.0 - implicit)
    if explicit_alpha < 1.0:
        return False
    beta_ev = max(0.0, float(memory.beta or 1.0) - 1.0)
    if C._sprt_enabled():
        llr = (
            explicit_alpha * C._SPRT_LOG_RATIO_VAL
            + beta_ev * C._SPRT_LOG_RATIO_INV
        )
        return llr >= C._SPRT_UPPER
    c = (1.0 + explicit_alpha) / (2.0 + explicit_alpha + beta_ev)
    return c >= config.settings.canon_min_confidence


# ── Writing evidence ──────────────────────────────────────────────────────


_SCRATCH_ROOTS: tuple[str, ...] = ()


def _scratch_roots() -> tuple[str, ...]:
    global _SCRATCH_ROOTS
    if not _SCRATCH_ROOTS:
        import tempfile

        roots = {"/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp",
                 "/var/folders", "/private/var/folders"}
        try:
            roots.add(os.path.realpath(tempfile.gettempdir()))
        except Exception:  # pragma: no cover
            pass
        _SCRATCH_ROOTS = tuple(sorted(roots))
    return _SCRATCH_ROOTS


def _is_scratch(path: str) -> bool:
    return any(path == r or path.startswith(r + os.sep) for r in _scratch_roots())


def _repo_root(path: str) -> str:
    """Nearest ancestor holding a ``.git`` entry (dir or worktree file), else
    ``path`` itself. Pure filesystem walk: no subprocess in a hook."""
    cur = path
    for _ in range(16):
        try:
            if os.path.exists(os.path.join(cur, ".git")):
                return cur
        except OSError:  # pragma: no cover
            break
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        cur = parent
    return path


def project_key(session: Session, project_path: str | None) -> str:
    """Stable identity for the project a session ran in.

    The registered Project's id when there is one, else the repository root
    (so a subdirectory or a second checkout does not look like another
    project), else the resolved path, else ``""``. Scratch space (temp dirs)
    is not a project: it maps to ``""`` so throwaway directories cannot
    manufacture cross-project breadth.
    """
    raw = (project_path or "").strip()
    if not raw:
        return ""
    try:
        from pathlib import Path

        # A bare name ("my-app") is a label, not a path: resolving it would
        # glue the current directory on and mint a bogus identity.
        if os.sep in raw or raw.startswith("~"):
            resolved = str(Path(raw).expanduser().resolve())
            if _is_scratch(resolved):
                return ""
        else:
            return raw[:512]
    except Exception:
        return raw[:512]
    root = _repo_root(resolved)
    try:

        for cand in (resolved, root):
            from memee.storage.projects import project_at

            proj = project_at(session, cand)
            if proj is not None:
                return str(proj.id)
    except Exception:
        pass
    return root[:512]


def _day(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%d")


def _family(model_name: str | None) -> str:
    if not model_name:
        return ""
    from memee.engine.models import get_model_family

    fam = get_model_family(model_name)
    return "" if fam == "unknown" else fam


def _bonus(
    session: Session,
    memory: Memory,
    polarity: str,
    pkey: str,
    family: str,
) -> float:
    """The existing bonus rules, applied to a fractional weight."""
    s = config.settings
    prior = (
        session.query(BehavioralEvidence.project_key, BehavioralEvidence.model_family)
        .filter(
            BehavioralEvidence.memory_id == memory.id,
            BehavioralEvidence.polarity == polarity,
        )
        .all()
    )
    seen_projects = {p for p, _f in prior if p} | set(memory.validated_project_ids or [])
    factor = 1.0
    if pkey and pkey not in seen_projects:
        factor *= s.cross_project_bonus
    elif polarity == POLARITY_SUPPORT:
        same = sum(1 for p, _f in prior if p == pkey)
        factor *= s.diminishing_factor ** same
    if family:
        from memee.engine.models import get_model_family

        src = get_model_family(memory.source_model) if memory.source_model else "unknown"
        seen_f = {f for _p, f in prior if f} | set(memory.model_families_seen or [])
        if src != "unknown":
            seen_f.add(src)
        if family not in seen_f:
            factor *= s.cross_model_bonus
    return factor


def _record(
    session: Session,
    memory: Memory,
    polarity: str,
    source: str,
    *,
    base_weight: float,
    project_key_: str,
    session_key: str,
    model_name: str | None,
    now: datetime | None,
    pair_key: str = "",
) -> float:
    """Shared body of :func:`record_support` / :func:`record_contra`.

    Returns the weight actually applied (0.0 when any guard declined).
    """
    from memee.engine import confidence as C
    from memee.storage.audit import (
        ACTION_INVALIDATE_BEHAVIORAL,
        ACTION_VALIDATE_BEHAVIORAL,
        log_event,
    )

    if not behavioral_enabled() or memory is None or not memory.id:
        return 0.0
    if memory.deprecated_at is not None:
        return 0.0
    if (memory.status or "active") != "active":
        return 0.0
    now = now or datetime.now(timezone.utc)
    day = _day(now)
    pkey = (project_key_ or "")[:512]
    skey = (session_key or "")[:255]
    key_for_dedupe = pair_key or pkey

    with session.no_autoflush:
        # Once per memory per project per day (per polarity). A conflict-loss
        # pair is deduped on the pair, ever — the same defeat is not new news.
        dup = session.query(BehavioralEvidence.id).filter(
            BehavioralEvidence.memory_id == memory.id,
            BehavioralEvidence.polarity == polarity,
            BehavioralEvidence.project_key == key_for_dedupe,
        )
        if not pair_key:
            dup = dup.filter(BehavioralEvidence.day == day)
        if dup.first() is not None:
            return 0.0

        today = (
            session.query(func.coalesce(func.sum(BehavioralEvidence.weight), 0.0))
            .filter(
                BehavioralEvidence.memory_id == memory.id,
                BehavioralEvidence.polarity == polarity,
                BehavioralEvidence.day == day,
            )
            .scalar()
        )
        room = daily_cap() - float(today or 0.0)

        total = _ledger_sum(session, memory.id, polarity)
        lifetime_room = float("inf")
        if polarity == POLARITY_SUPPORT:
            if is_contested(memory):
                return 0.0
            explicit = max(0.0, float(memory.alpha or 1.0) - 1.0 - total)
            lifetime_room = IMPLICIT_BASE_CAP + EXPLICIT_RATIO * explicit - total
            room = min(room, lifetime_room)
        else:
            room = min(room, CONTRA_CAP - total)

        fam = _family(model_name)
        w = base_weight * _bonus(
            session, memory, polarity,
            "" if pair_key else pkey, fam,
        )
        w = min(w, room)
        breadth_only = False
        if w < _MIN_WEIGHT:
            # The lifetime implicit cap stops α from moving, but the use in a
            # corroborated session still happened. Without a row the session
            # vanished from the breadth count too, so a memory used for two
            # months could look as narrow as its first fortnight. Book it at
            # weight 0: breadth evidence, no posterior movement, no audit row.
            if not (
                polarity == POLARITY_SUPPORT
                and lifetime_room < _MIN_WEIGHT
                and daily_cap() - float(today or 0.0) >= _MIN_WEIGHT
            ):
                return 0.0
            w = 0.0
            breadth_only = True

    prior_maturity = memory.maturity or MaturityLevel.HYPOTHESIS.value
    C._backfill_alpha_beta(memory)
    if polarity == POLARITY_SUPPORT:
        memory.alpha = float(memory.alpha or 1.0) + w
    else:
        memory.beta = float(memory.beta or 1.0) + w
    memory.confidence_score = max(0.01, min(0.99, C._posterior_mean(memory)))

    session.add(BehavioralEvidence(
        memory_id=memory.id, polarity=polarity, source=source,
        weight=w, project_key=key_for_dedupe, session_key=skey,
        model_family=fam, day=day, created_at=now,
    ))
    # Flush so the maturity evaluation below (which reads the ledger for the
    # breadth and canon gates) sees the row just written.
    session.flush()

    evaluated = C.evaluate_maturity(memory)
    if polarity == POLARITY_SUPPORT:
        # Never demote on support; never above the behavioural ceiling.
        resolved = C._no_demotion(prior_maturity, evaluated)
        if resolved == MaturityLevel.DEPRECATED.value:
            resolved = prior_maturity  # support never retires either
        if _RANK.get(resolved, -1) > _RANK[CEILING] and prior_maturity != resolved:
            resolved = CEILING
        memory.maturity = resolved
        action = ACTION_VALIDATE_BEHAVIORAL
    else:
        if evaluated == MaturityLevel.DEPRECATED.value:
            evaluated = prior_maturity  # inferred evidence never retires
        if prior_maturity == MaturityLevel.CANON.value:
            evaluated = prior_maturity  # canon is re-judged by the lifecycle
        memory.maturity = evaluated
        action = ACTION_INVALIDATE_BEHAVIORAL
    if breadth_only:
        return 0.0
    log_event(
        session, action, memory,
        actor_agent="behavioral", actor_session=skey,
    )
    return w


def record_support(
    session: Session,
    memory: Memory,
    *,
    source: str = SOURCE_OUTCOME,
    project_key_: str = "",
    session_key: str = "",
    model_name: str | None = None,
    now: datetime | None = None,
    weight_factor: float = 1.0,
) -> float:
    """Fractional α for a memory *used* in a corroborated session.

    Callers must already have established the corroboration; this function
    owns every other guard. ``weight_factor`` (clamped to ``[0, 1]``) can only
    *shrink* the base weight — a caller with weaker evidence than a
    corroborated session (the usage judge on an uncorroborated one) books
    less, never more. Never raises.
    """
    try:
        factor = max(0.0, min(1.0, float(weight_factor)))
        return _record(
            session, memory, POLARITY_SUPPORT, source,
            base_weight=support_weight() * factor, project_key_=project_key_,
            session_key=session_key, model_name=model_name, now=now,
        )
    except Exception as exc:  # pragma: no cover — a nudge is never worth a hook
        logger.debug("behavioral: support failed: %s", exc)
        return 0.0


def record_contra(
    session: Session,
    memory: Memory,
    *,
    source: str,
    project_key_: str = "",
    session_key: str = "",
    model_name: str | None = None,
    now: datetime | None = None,
    pair_key: str = "",
) -> float:
    """Fractional β for a contrary outcome. Never raises."""
    try:
        base = CONTRA_WEIGHTS.get(source, CONTRA_WEIGHTS[SOURCE_FIX_COMMIT])
        return _record(
            session, memory, POLARITY_CONTRA, source,
            base_weight=base, project_key_=project_key_,
            session_key=session_key, model_name=model_name, now=now,
            pair_key=pair_key,
        )
    except Exception as exc:  # pragma: no cover
        logger.debug("behavioral: contra failed: %s", exc)
        return 0.0


# ── Session corroboration marker ──────────────────────────────────────────


def mark_session_corroborated(session: Session, session_key: str) -> None:
    """Remember that this conversation ended in corroborated work, so the
    SessionEnd transcript miner (which cannot see commits or test runs) can
    credit tool-grounded usage. One audit row per session, ``memory_id`` NULL."""
    from memee.storage.audit import ACTION_SESSION_CORROBORATED, AuditEvent, log_event

    key = (session_key or "").strip()[:255]
    if not key:
        return
    try:
        exists = (
            session.query(AuditEvent.id)
            .filter(
                AuditEvent.action == ACTION_SESSION_CORROBORATED,
                AuditEvent.actor_session == key,
            )
            .first()
        )
        if exists is None:
            log_event(
                session, ACTION_SESSION_CORROBORATED,
                actor_agent="behavioral", actor_session=key,
            )
    except Exception:  # pragma: no cover
        pass


def session_corroborated(session: Session, session_key: str) -> bool:
    from memee.storage.audit import ACTION_SESSION_CORROBORATED, AuditEvent

    key = (session_key or "").strip()[:255]
    if not key:
        return False
    try:
        return (
            session.query(AuditEvent.id)
            .filter(
                AuditEvent.action == ACTION_SESSION_CORROBORATED,
                AuditEvent.actor_session == key,
            )
            .first()
            is not None
        )
    except Exception:
        return False


# ── Contrary outcomes ─────────────────────────────────────────────────────

_PATH_RE = re.compile(r"^\+\+\+ (?:b/)?(\S+)", re.MULTILINE)


def _terms(text: str) -> set[str]:
    """Informative lowercase word tokens (no query expansion)."""
    from memee.engine.router import (
        _CHITCHAT_FILLERS,
        _CONSCIENCE_STOPWORDS,
        _WORD_RE,
    )

    toks = {t.lower() for t in _WORD_RE.findall(text or "") if len(t) >= 4}
    return toks - _CONSCIENCE_STOPWORDS - _CHITCHAT_FILLERS


def area_overlap(memory: Memory, commit_message: str, diff_text: str = "") -> int:
    """How many informative terms the memory (title + tags) shares with the
    commit message and the changed file paths. Domain-agnostic: no language
    or file-type lists, only vocabulary overlap."""
    mem_terms = _terms(
        f"{memory.title or ''} {' '.join(str(t) for t in (memory.tags or []))}"
    )
    paths = " ".join(_PATH_RE.findall(diff_text or ""))
    area_terms = _terms(f"{commit_message or ''} {paths}")
    return len(mem_terms & area_terms)


def applied_overlap(memory: Memory, text: str) -> int:
    """Shared informative terms between a memory (title + tags) and prose."""
    mem_terms = _terms(
        f"{memory.title or ''} {' '.join(str(t) for t in (memory.tags or []))}"
    )
    return len(mem_terms & _terms(text or ""))


def shown_memory_ids(
    session: Session, session_key: str, *, window_minutes: int,
    lookback_minutes: int | None = None,
) -> list[str]:
    """Memories the session's briefings showed in the routed layer, consumed
    or not (a fix commit lands *after* the Stop that consumed the event)."""
    from memee.engine.telemetry import BRIEFING_MARKER
    from memee.storage.models import SearchEvent, SearchRankingSnapshot

    key = (session_key or "").strip()[:255]
    minutes = SESSION_HOURS * 60 if key else window_minutes
    if lookback_minutes is not None:
        minutes = lookback_minutes
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    q = session.query(SearchEvent.id).filter(
        SearchEvent.ranker_version == BRIEFING_MARKER,
        SearchEvent.created_at >= cutoff,
    )
    q = q.filter(
        SearchEvent.session_id == key if key else SearchEvent.session_id.is_(None)
    )
    event_ids = [r[0] for r in q.order_by(SearchEvent.created_at.desc()).limit(50)]
    if not event_ids:
        return []
    ids: list[str] = []
    for (mid,) in (
        session.query(SearchRankingSnapshot.memory_id)
        .filter(SearchRankingSnapshot.event_id.in_(event_ids))
        .all()
    ):
        if mid and mid not in ids:
            ids.append(mid)
    return ids


def record_fix_commit_contra(
    session: Session,
    *,
    session_id: str | None,
    project_path: str | None,
    commit_message: str,
    diff_text: str = "",
    model_name: str | None = None,
) -> dict:
    """A fix/revert commit followed a briefing: memories shown in this session
    whose own vocabulary overlaps the area that needed fixing get a fractional
    β. Never raises; returns ``{"contra": n, "memories": [id…]}``."""
    out: dict = {"contra": 0, "memories": []}
    try:
        from memee.engine.outcome import (
            _is_always_shown,
            _is_fix_commit,
            _outcome_learning_enabled,
            window_minutes,
        )
        from memee.engine.telemetry import _telemetry_enabled, _usage_learning_enabled
        from memee.storage.brains import active_brain
        from memee.storage.staging import active_memories

        if not (
            behavioral_enabled() and _outcome_learning_enabled()
            and _telemetry_enabled() and _usage_learning_enabled()
        ):
            return out
        if not _is_fix_commit(commit_message):
            return out
        skey = (session_id or "").strip()[:255]
        ids = shown_memory_ids(session, skey, window_minutes=window_minutes())
        if not ids:
            return out
        rows = active_brain(
            active_memories(session.query(Memory).filter(Memory.id.in_(ids)))
        ).all()
        pkey = project_key(session, project_path)
        for mem in rows:
            if mem.deprecated_at is not None or _is_always_shown(mem):
                continue
            if area_overlap(mem, commit_message, diff_text) < MIN_AREA_OVERLAP:
                continue
            w = record_contra(
                session, mem, source=SOURCE_FIX_COMMIT, project_key_=pkey,
                session_key=skey, model_name=model_name,
            )
            if w:
                out["contra"] += 1
                out["memories"].append(mem.id)
        if out["contra"]:
            session.commit()
        return out
    except Exception as exc:  # pragma: no cover
        logger.debug("behavioral: fix-commit contra failed: %s", exc)
        try:
            session.rollback()
        except Exception:
            pass
        return {"contra": 0, "memories": []}


def record_conflict_losses(
    session: Session, *, limit: int = 200, commit: bool = True
) -> dict:
    """Flagged memories that *lost*: their ``contradicts`` counterparty is
    validated/canon, unflagged, and clearly better evidenced. The loser gets a
    fractional β, once per pair, ever. Meant for the nightly dream pass."""
    out: dict = {"losers": 0, "memories": []}
    if not behavioral_enabled():
        return out
    try:
        from memee.storage.brains import active_brain
        from memee.storage.staging import active_memories

        winners_rank = (
            MaturityLevel.VALIDATED.value, MaturityLevel.CANON.value,
        )
        flagged = active_brain(
            active_memories(
                session.query(Memory).filter(
                    Memory.has_conflict.is_(True),
                    Memory.deprecated_at.is_(None),
                )
            )
        ).limit(limit).all()
        for loser in flagged:
            if (loser.maturity or "") in winners_rank:
                continue
            edges = session.query(MemoryConnection).filter(
                MemoryConnection.relationship_type == "contradicts",
                (MemoryConnection.source_id == loser.id)
                | (MemoryConnection.target_id == loser.id),
            ).all()
            for edge in edges:
                other_id = edge.target_id if edge.source_id == loser.id else edge.source_id
                other = session.get(Memory, other_id)
                if (
                    other is None or other.deprecated_at is not None
                    or (other.status or "active") != "active"
                    or other.has_conflict
                    or (other.maturity or "") not in winners_rank
                    or (other.confidence_score or 0) <= (loser.confidence_score or 0)
                ):
                    continue
                w = record_contra(
                    session, loser, source=SOURCE_CONFLICT_LOSS,
                    pair_key=f"conflict:{other_id}",
                )
                if w:
                    out["losers"] += 1
                    out["memories"].append(loser.id)
                    break
        if out["losers"] and commit:
            session.commit()
        return out
    except Exception as exc:  # pragma: no cover
        logger.debug("behavioral: conflict losses failed: %s", exc)
        if commit:
            try:
                session.rollback()
            except Exception:
                pass
        return {"losers": 0, "memories": []}


def support_many(
    session: Session,
    memories: Iterable[Memory],
    *,
    source: str,
    project_key_: str,
    session_key: str,
    model_name: str | None = None,
) -> list[Memory]:
    """:func:`record_support` over several memories; returns those credited."""
    credited: list[Memory] = []
    for mem in memories:
        if record_support(
            session, mem, source=source, project_key_=project_key_,
            session_key=session_key, model_name=model_name,
        ):
            credited.append(mem)
    return credited
