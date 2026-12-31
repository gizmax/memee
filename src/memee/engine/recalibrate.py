"""One-shot repair: make ``confidence_score`` honest again (v2.4.23).

Background — two compounding bugs, both fixed in code alongside this repair:

1. ``dream._count_well_connected_memories`` (formerly ``_boost_connected_
   memories``) used to add ``0.02 * avg_neighbor_confidence * len_factor``
   straight onto ``memory.confidence_score`` every dream cycle, bypassing
   the Beta posterior (``alpha``/``beta``) entirely.
2. ``confidence._backfill_alpha_beta`` re-seeds a zero-evidence memory's
   ``alpha``/``beta`` from whatever ``confidence_score`` currently holds.
   That is correct for the ONE legitimate case it exists for (a fresh
   write-time seed — see ``quality_gate.run_quality_gate``'s
   ``initial_confidence = 0.5 * SOURCE_MULTIPLIERS[source]``), but it also
   means any *illegitimate* direct write to ``confidence_score`` — bug (1)
   above — gets laundered into ``alpha``/``beta`` on the next validate /
   invalidate / ``evaluate_maturity`` call, as if it were real evidence.

The combination produced rows like ``alpha=1.98, beta=0.02`` (posterior
mean 0.99) on memories with **zero** validations, invalidations or
applications — most visibly on ``source_type='import'`` rows, which spend
the longest in ``hypothesis``/``tested`` (nobody actively validates
historical imports) and so get hit by the nightly boost for the most
cycles.

This module is the repair for data already written before the code fix:
it walks every ``Memory`` row and

  * always recomputes ``confidence_score`` from the current posterior
    (``alpha / (alpha + beta)``, clamped) — the derivation the rest of the
    system already assumes ``confidence_score`` satisfies;
  * additionally RESETS ``alpha``/``beta``/``confidence_score`` for rows
    ``confidence.is_unseeded_prior`` flags as carrying no real evidence
    (zero validations/invalidations AND ``alpha+beta`` still at the
    zero-evidence seed weight) back to the honest prior implied by the
    row's ``source_type`` (``0.5 * SOURCE_MULTIPLIERS[source_type]`` — the
    exact formula ``run_quality_gate`` uses at record time). A legitimately
    evidence-scaled seed — e.g. an import-cluster consolidation via
    ``import_cluster.seed_confidence_evidence``, whose ``alpha+beta =
    cluster_size + 2`` — sits well above that seed weight and is left
    untouched: it is a real (if soft) importance signal, not a corrupted
    one.

Dry-run by default (matches ``memee polish``): nothing is written unless
``apply=True``, and every changed row gets one ``AuditEvent`` (action
``recalibrate``) when applied.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from memee.storage.models import Memory

#: Confidence histogram buckets for the before/after report. The top bucket
#: is split at 0.95 because that is exactly the threshold the bug report
#: used to characterise "not evidence-based" — see the module docstring.
_HIST_EDGES: list[tuple[float, float, str]] = [
    (0.0, 0.2, "0.00-0.20"),
    (0.2, 0.4, "0.20-0.40"),
    (0.4, 0.6, "0.40-0.60"),
    (0.6, 0.8, "0.60-0.80"),
    (0.8, 0.95, "0.80-0.95"),
    (0.95, 1.01, "0.95-1.00"),
]


def _bucket_label(conf: float) -> str:
    for lo, hi, label in _HIST_EDGES:
        if lo <= conf < hi:
            return label
    return _HIST_EDGES[-1][2]


def confidence_histogram(confidences: list[float]) -> dict[str, int]:
    """Bucket counts, always with every bucket present (0 included)."""
    hist = {label: 0 for _, _, label in _HIST_EDGES}
    for c in confidences:
        hist[_bucket_label(float(c))] += 1
    return hist


def _zero_evidence_high_conf(memories: list[Memory], threshold: float = 0.95) -> int:
    """Count of memories at/above ``threshold`` confidence with NO
    validations, invalidations or applications — the exact "confidence
    numbers are not evidence-based" signature this repair targets."""
    return sum(
        1
        for m in memories
        if float(m.confidence_score or 0.0) >= threshold
        and not (m.validation_count or 0)
        and not (m.invalidation_count or 0)
        and not (m.application_count or 0)
    )


@dataclass
class RecalibrationResult:
    total: int = 0
    #: Rows whose alpha/beta/confidence_score were reset to the honest
    #: zero-evidence source-type prior (the corrupted-import-prior fix).
    reset_priors: int = 0
    #: Rows where confidence_score merely drifted from posterior mean
    #: (alpha/beta untouched) and was re-derived.
    rederived: int = 0
    unchanged: int = 0
    zero_evidence_high_conf_before: int = 0
    zero_evidence_high_conf_after: int = 0
    before_histogram: dict[str, int] = field(default_factory=dict)
    after_histogram: dict[str, int] = field(default_factory=dict)
    digest: list[str] = field(default_factory=list)
    applied: bool = False


def run_recalibration(
    session: Session,
    *,
    apply: bool = False,
    digest_limit: int = 20,
) -> RecalibrationResult:
    """Recompute confidence from the posterior for every memory; reset the
    bogus zero-evidence priors. Dry-run unless ``apply=True``.

    Deliberately NOT scoped to the active brain or to circulating
    (non-staged) rows — unlike ``dream``/``polish``, which are knowledge-
    quality passes over the working set, this is a data-integrity repair.
    A corrupted prior on a staged row or a different brain is still
    corrupted; the repair fixes every ``Memory`` row in the database.
    """
    from memee.engine.confidence import (
        confidence_from_posterior,
        is_unseeded_prior,
        seed_zero_evidence_prior,
    )
    from memee.engine.quality_gate import SOURCE_MULTIPLIERS
    from memee.storage.audit import ACTION_RECALIBRATE, log_event

    memories = session.query(Memory).all()
    result = RecalibrationResult(total=len(memories))

    before_confs = [float(m.confidence_score or 0.5) for m in memories]
    result.before_histogram = confidence_histogram(before_confs)
    result.zero_evidence_high_conf_before = _zero_evidence_high_conf(memories)

    for m in memories:
        before_conf = float(m.confidence_score or 0.5)
        before_alpha = float(m.alpha or 1.0)
        before_beta = float(m.beta or 1.0)
        changed = False
        kind = None

        if is_unseeded_prior(m):
            mult = SOURCE_MULTIPLIERS.get(m.source_type or "unknown", 1.0)
            honest_conf = 0.5 * mult
            # No-op if the row already sits at its honest value (nothing
            # to reset — e.g. a fresh, never-touched row created after the
            # dream fix landed). is_unseeded_prior + backfill's identical
            # seed formula means confidence equality implies alpha/beta
            # equality too, so comparing confidence alone is sufficient.
            if abs(honest_conf - before_conf) > 1e-6:
                seed_zero_evidence_prior(m, honest_conf)
                changed = True
                kind = "reset_prior"
        else:
            derived = confidence_from_posterior(m)
            if abs(derived - before_conf) > 1e-9:
                m.confidence_score = derived
                changed = True
                kind = "rederived"

        if changed:
            if kind == "reset_prior":
                result.reset_priors += 1
            else:
                result.rederived += 1
            if len(result.digest) < digest_limit:
                title = (m.title or "")[:60]
                result.digest.append(
                    f"[{(m.id or '')[:8]}] {title!r} source={m.source_type or 'unknown'} "
                    f"({kind}): conf {before_conf:.2f}->{float(m.confidence_score):.2f}, "
                    f"alpha {before_alpha:.2f}->{float(m.alpha):.2f}, "
                    f"beta {before_beta:.2f}->{float(m.beta):.2f}"
                )
            if apply:
                log_event(session, ACTION_RECALIBRATE, m, commit=False)
        else:
            result.unchanged += 1

    after_confs = [float(m.confidence_score or 0.5) for m in memories]
    result.after_histogram = confidence_histogram(after_confs)
    result.zero_evidence_high_conf_after = _zero_evidence_high_conf(memories)

    result.applied = apply
    if apply:
        session.commit()
    else:
        session.rollback()

    return result
