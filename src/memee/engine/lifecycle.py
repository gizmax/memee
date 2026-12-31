"""Memory lifecycle management: aging, expiry, promotion, deprecation."""

from datetime import timedelta, timezone

from sqlalchemy.orm import Session

from memee.config import settings
from memee.engine.confidence import evaluate_maturity
from memee.storage.audit import ACTION_DEPRECATE, ACTION_PROMOTE, log_event
from memee.storage.models import (
    MaturityLevel,
    Memory,
    MemoryConnection,
    MemoryType,
    utcnow,
)


def _build_canon_dependent_index(session: Session) -> set[str]:
    """Return memory ids that any CANON memory currently depends on.

    R9: deprecation should NOT auto-fire on a memory that holds up a CANON
    pattern. Removing the prerequisite while CANON still references it
    breaks the chain. Returns the set of target_ids guarded by this rule.
    """
    rows = (
        session.query(MemoryConnection.target_id)
        .join(Memory, Memory.id == MemoryConnection.source_id)
        .filter(
            MemoryConnection.relationship_type == "depends_on",
            Memory.maturity == MaturityLevel.CANON.value,
        )
        .all()
    )
    return {tid for (tid,) in rows}


def _supersedes_proposals(session: Session) -> list[dict]:
    """R9: collect (winner, loser) pairs for memories targeted by a
    ``supersedes`` edge. We do NOT auto-deprecate the loser — supersedes
    inference can have false positives, and auto-flipping kills the loser
    before a human verifies. Instead, return them as digest entries the
    operator can act on (or `memee deprecate <id>` manually).
    """
    rows = (
        session.query(
            MemoryConnection.source_id,
            MemoryConnection.target_id,
        )
        .filter(MemoryConnection.relationship_type == "supersedes")
        .all()
    )
    if not rows:
        return []
    ids = {tid for _src, tid in rows} | {sid for sid, _tgt in rows}
    mems = session.query(Memory).filter(Memory.id.in_(ids)).all()
    by_id = {m.id: m for m in mems}
    proposals: list[dict] = []
    for src, tgt in rows:
        winner = by_id.get(src)
        loser = by_id.get(tgt)
        if not (winner and loser):
            continue
        if loser.maturity == MaturityLevel.DEPRECATED.value:
            continue  # already handled
        proposals.append(
            {
                "winner_id": winner.id,
                "winner_title": winner.title,
                "loser_id": loser.id,
                "loser_title": loser.title,
            }
        )
    return proposals


#: Prefixes of ``deprecated_reason`` written by the clock, not by a judgement.
AGE_REASONS = ("Auto-archived:", "Auto-expired:")


def is_durable(memory: Memory) -> bool:
    """True when age alone must not retire ``memory``.

    "Unused" is only evidence of uselessness where use is reliably recorded,
    and it is not: a memory an agent read and followed without citing it
    counts as never used. A decision stays in force until a newer one replaces
    it or a person retires it; the same goes for what a person wrote or
    pinned, and for both sides of a consolidated rule (retiring a member
    would make ``consolidate undo`` lossy).
    """
    if memory.type == MemoryType.DECISION.value or memory.scope == "team":
        return True
    if (memory.source_type or "") == "human" or bool(memory.is_authoritative):
        return True
    ctx = memory.context if isinstance(memory.context, dict) else {}
    return bool(ctx.get("consolidated_from") or ctx.get("consolidated_into"))


def aged_out_memories(
    session: Session, *, memory_type: str = "", since=None,
) -> list[Memory]:
    """Memories of the active brain that the clock retired, newest first."""
    from sqlalchemy import or_

    from memee.storage.brains import active_brain

    q = active_brain(session.query(Memory)).filter(
        Memory.maturity == MaturityLevel.DEPRECATED.value,
        or_(*(Memory.deprecated_reason.like(f"{p}%") for p in AGE_REASONS)),
    )
    if memory_type:
        q = q.filter(Memory.type == memory_type)
    if since is not None:
        q = q.filter(Memory.deprecated_at >= since)
    return q.order_by(Memory.deprecated_at.desc()).all()


def restore_memory(session: Session, memory: Memory, *, commit: bool = True) -> Memory:
    """Put a deprecated memory back into circulation as a hypothesis.

    The next aging cycle re-derives its rung from the evidence it carries.
    """
    from memee.storage.audit import ACTION_RESTORE

    memory.maturity = MaturityLevel.HYPOTHESIS.value
    memory.deprecated_at = None
    memory.deprecated_reason = None
    log_event(session, ACTION_RESTORE, memory)
    if commit:
        session.commit()
    return memory


def run_aging_cycle(session: Session) -> dict:
    """Run a full aging cycle across all memories.

    1. Expire old hypotheses that were never validated
    2. Auto-deprecate low-confidence memories with sufficient applications
    3. Re-evaluate maturity for all active memories

    R9 changes:
    - Memories depended on by CANON entries are protected from auto-deprecation
      (other patterns reference them; killing them breaks the chain).
    - Supersession edges produce proposals in the digest, not auto-deprecation.
      Manual review keeps thrashing in check on small corpora where inference
      is loose.

    Returns stats dict: {expired, deprecated, promoted, unchanged,
    skipped_canon_dependent, supersession_proposals}
    """
    now = utcnow()
    stats: dict = {
        "expired": 0,
        "deprecated": 0,
        "promoted": 0,
        "unchanged": 0,
        "skipped_canon_dependent": 0,
        "supersession_proposals": [],
    }

    canon_dependents = _build_canon_dependent_index(session)
    stats["supersession_proposals"] = _supersedes_proposals(session)

    # Scope to the active brain's CIRCULATING rows. Without the staging filter
    # a staged draft was aged and could climb to canon here (Phase 4 promotion
    # guards against exactly this, but Phase 6 aging didn't), so it would arrive
    # already-canon the moment it was `stage commit`ed. active_brain keeps one
    # brain's aging from touching another's rows.
    from memee.storage.brains import active_brain as _active_brain
    from memee.storage.staging import active_memories as _circulating

    aging_pool = (
        _active_brain(
            _circulating(
                session.query(Memory).filter(
                    Memory.maturity != MaturityLevel.DEPRECATED.value
                )
            )
        )
        .all()
    )

    for memory in aging_pool:
        if memory.scope == "team":  # the team decides about its notes (memee.team)
            continue
        old_maturity = memory.maturity
        durable = is_durable(memory)

        # 1. Expire stale hypotheses
        if not durable and memory.maturity == MaturityLevel.HYPOTHESIS.value:
            ttl = timedelta(days=settings.hypothesis_ttl_days)
            created = memory.created_at
            if created and created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created and (now - created) > ttl:
                if memory.validation_count == 0:
                    memory.maturity = MaturityLevel.DEPRECATED.value
                    memory.deprecated_at = now
                    memory.deprecated_reason = (
                        f"Auto-expired: hypothesis not validated within "
                        f"{settings.hypothesis_ttl_days} days"
                    )
                    stats["expired"] += 1
                    log_event(session, ACTION_DEPRECATE, memory)
                    continue

        # 1b. Auto-archive: never-used memories past ``archive_unused_days``
        archive_days = settings.archive_unused_days
        if (
            not durable
            and archive_days > 0
            and memory.application_count == 0
            and memory.validation_count == 0
        ):
            created = memory.created_at
            if created and created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created and (now - created) > timedelta(days=archive_days):
                if memory.id in canon_dependents:
                    stats["skipped_canon_dependent"] += 1
                else:
                    memory.maturity = MaturityLevel.DEPRECATED.value
                    memory.deprecated_at = now
                    memory.deprecated_reason = (
                        "Auto-archived: never used or validated in "
                        f"{archive_days} days"
                    )
                    stats["expired"] += 1
                    log_event(session, ACTION_DEPRECATE, memory)
                continue

        # 1c. Stale detection: high invalidation ratio = dying knowledge.
        # R12 P1: when ``MEMEE_CALIBRATED_CONFIDENCE`` is on, gate via the
        # Beta-Binomial posterior instead of the raw ratio. The raw ratio
        # is sample-size-blind — 1 invalidation against 2 validations
        # (ratio=0.33, posterior with Beta(2,2)=0.40) shouldn't fire the
        # same way 6 invalidations against 4 (ratio=0.6, posterior=0.43)
        # would. Default off; production stays on the raw rule until we
        # trust the curve.
        if memory.invalidation_count and memory.validation_count:
            from memee.engine.calibration import (
                beta_binomial_posterior,
                is_enabled as _calib_enabled,
            )

            inv_ratio = memory.invalidation_count / (
                memory.validation_count + memory.invalidation_count
            )
            if _calib_enabled():
                # Posterior > 0.4 fires deprecation. Equivalent in spirit
                # to the raw 0.6 ratio gate but smoother on small samples.
                posterior_invalid = 1.0 - beta_binomial_posterior(memory)
                fires = posterior_invalid > 0.4 and memory.application_count >= 3
                reason_suffix = (
                    f"Beta-Binomial posterior P(invalid|data)={posterior_invalid:.2f}"
                )
            else:
                fires = inv_ratio > 0.6 and memory.application_count >= 3
                reason_suffix = (
                    f"{inv_ratio:.0%} invalidation rate "
                    f"({memory.invalidation_count} of "
                    f"{memory.validation_count + memory.invalidation_count} validations)"
                )
            if fires:
                if memory.id in canon_dependents:
                    stats["skipped_canon_dependent"] += 1
                else:
                    memory.maturity = MaturityLevel.DEPRECATED.value
                    memory.deprecated_at = now
                    memory.deprecated_reason = f"Auto-deprecated: {reason_suffix}"
                    stats["deprecated"] += 1
                    log_event(session, ACTION_DEPRECATE, memory)
                continue

        # 2. Re-evaluate maturity
        new_maturity = evaluate_maturity(memory)
        if new_maturity != old_maturity:
            if (
                new_maturity == MaturityLevel.DEPRECATED.value
                and memory.id in canon_dependents
            ):
                # CANON depends on this; refuse auto-deprecation. Keep at the
                # same maturity until the canon dependent moves first.
                stats["skipped_canon_dependent"] += 1
                continue
            memory.maturity = new_maturity
            if new_maturity == MaturityLevel.DEPRECATED.value:
                memory.deprecated_at = now
                memory.deprecated_reason = (
                    f"Auto-deprecated: confidence {memory.confidence_score:.2f} "
                    f"below threshold after {memory.application_count} applications"
                )
                stats["deprecated"] += 1
            else:
                stats["promoted"] += 1
            # v2.4.20 (plan 2.3): the aging cycle is the one place every
            # automatic maturity transition passes through, so it is
            # where promote/deprecate get audited. One row per actual
            # transition — "unchanged" is the overwhelming majority and
            # logs nothing, which keeps the nightly job's audit volume
            # proportional to what actually happened.
            log_event(
                session,
                ACTION_DEPRECATE
                if new_maturity == MaturityLevel.DEPRECATED.value
                else ACTION_PROMOTE,
                memory,
            )
        else:
            stats["unchanged"] += 1

    session.commit()
    return stats


def purge_memory(session: Session, memory: Memory) -> dict:
    """Hard-delete a memory and everything that quotes it. Irreversible.

    ``deprecate`` is the normal end of a memory's life: the row stays,
    the briefing stops showing it, and the evidence trail survives. This
    is the other thing — the one a GDPR erasure request or a leaked
    secret needs, where the body must stop existing.

    Three classes of reference have to be dealt with by hand, because
    the FK cascade does not cover them:

      * ``impact_events`` — FK to ``memories.id`` with no ``ON DELETE``,
        so the delete would simply fail; and ``memory_shown`` holds a
        copy of the body, which must go with it.
      * ``search_ranking_snapshots`` — no FK at all; rows would dangle.
      * ``search_events`` — no FK; the id references are nulled rather
        than dropped, since telemetry about *a* retrieval stays valid
        once the memory it named is gone.

    Everything else (tags, project links, validations, connections, the
    decision/anti-pattern child rows) is ``ON DELETE CASCADE``, and the
    FTS row is removed by the ``memories_fts_ad`` trigger.

    The caller is expected to have written the tombstone already —
    ``before_hash`` can only be computed while the body still exists.

    Returns a count of what was removed, per table.
    """
    from sqlalchemy import update

    from memee.engine.impact import ImpactEvent
    from memee.storage.models import (
        MemoryConnection as _Conn,
        MemoryRevision as _Revision,
        MemoryTag,
        MemoryValidation,
        ProjectMemory,
        SearchEvent,
        SearchRankingSnapshot,
    )

    memory_id = memory.id
    removed = {
        "impact_events": session.query(ImpactEvent)
        .filter(ImpactEvent.memory_id == memory_id)
        .delete(synchronize_session=False),
        "search_ranking_snapshots": session.query(SearchRankingSnapshot)
        .filter(SearchRankingSnapshot.memory_id == memory_id)
        .delete(synchronize_session=False),
        "project_memories": session.query(ProjectMemory)
        .filter(ProjectMemory.memory_id == memory_id)
        .count(),
        "validations": session.query(MemoryValidation)
        .filter(MemoryValidation.memory_id == memory_id)
        .count(),
        "tags": session.query(MemoryTag)
        .filter(MemoryTag.memory_id == memory_id)
        .count(),
        # v2.4.21: body history goes with the body. The rows themselves
        # are removed by the FK cascade below; this is the count for the
        # "Also removed:" line so a purge reports what it destroyed.
        "revisions": session.query(_Revision)
        .filter(_Revision.memory_id == memory_id)
        .count(),
        "connections": session.query(_Conn)
        .filter(
            (_Conn.source_id == memory_id) | (_Conn.target_id == memory_id)
        )
        .count(),
    }

    session.execute(
        update(SearchEvent)
        .where(SearchEvent.top_memory_id == memory_id)
        .values(top_memory_id=None)
    )
    session.execute(
        update(SearchEvent)
        .where(SearchEvent.accepted_memory_id == memory_id)
        .values(accepted_memory_id=None, position_of_accepted=None)
    )
    # A memory promoted from this one keeps its own body but loses a
    # pointer that no longer resolves.
    session.execute(
        update(Memory)
        .where(Memory.promoted_from == memory_id)
        .values(promoted_from=None)
    )

    # ORM delete (not a bulk DELETE) so the configured relationship
    # cascades run and the FTS delete trigger sees the row.
    session.delete(memory)
    session.commit()
    return removed


def deprecate_memory(
    session: Session, memory: Memory, reason: str
) -> Memory:
    """Manually deprecate a memory with a reason."""
    memory.maturity = MaturityLevel.DEPRECATED.value
    memory.deprecated_at = utcnow()
    memory.deprecated_reason = reason
    log_event(session, ACTION_DEPRECATE, memory)
    session.commit()
    return memory


def get_expiring_memories(session: Session, within_days: int = 7) -> list[Memory]:
    """Get hypothesis memories that will expire within N days.

    A hypothesis expires at ``created_at + hypothesis_ttl_days``. We return
    the ones whose expiry is within ``within_days`` from now — i.e. those
    already at least ``(ttl - within_days)`` old. Without this age filter
    the function returned every unvalidated hypothesis regardless of age.
    """
    now = utcnow()
    ttl = timedelta(days=settings.hypothesis_ttl_days)
    warn_threshold = now - (ttl - timedelta(days=within_days))

    return (
        session.query(Memory)
        .filter(
            Memory.maturity == MaturityLevel.HYPOTHESIS.value,
            Memory.validation_count == 0,
            Memory.created_at < warn_threshold,
        )
        .all()
    )
