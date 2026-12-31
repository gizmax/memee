"""v2.4.23 — confidence numbers must be evidence-based.

Two compounding bugs produced rows like ``alpha=1.98, beta=0.02``
(confidence 0.99) on memories with zero validations/invalidations/
applications — most visibly ``source_type='import'`` rows:

1. ``dream._boost_connected_memories`` (now ``_count_well_connected_
   memories``) added a "connectedness" boost straight onto
   ``confidence_score``, bypassing the Beta posterior.
2. ``confidence._backfill_alpha_beta`` re-seeds a zero-evidence memory's
   alpha/beta from whatever ``confidence_score`` currently holds, so that
   boost got laundered into alpha/beta as if it were real evidence on the
   next validate/invalidate/``evaluate_maturity`` call.

These tests pin: (a) the new confidence.py helpers, (b) the
``engine/recalibrate.py`` repair pass end to end, (c) the ``memee
recalibrate`` CLI surface.
"""

from __future__ import annotations

from click.testing import CliRunner

from memee.engine.confidence import (
    confidence_from_posterior,
    is_unseeded_prior,
    seed_zero_evidence_prior,
)
from memee.engine.import_cluster import seed_confidence_evidence
from memee.engine.quality_gate import SOURCE_MULTIPLIERS
from memee.engine.recalibrate import run_recalibration
from memee.storage.audit import ACTION_RECALIBRATE, AuditEvent
from memee.storage.models import MaturityLevel, Memory, MemoryType


def _corrupted_import_memory(**overrides) -> Memory:
    """Reproduce the exact bug signature: a zero-evidence import row whose
    alpha/beta got laundered from a dream-boosted confidence_score."""
    defaults = dict(
        type=MemoryType.PATTERN.value,
        title="Imported rule about timeouts",
        content="Always set a request timeout.",
        tags=["import"],
        source_type="import",
        maturity=MaturityLevel.HYPOTHESIS.value,
        confidence_score=0.99,
        alpha=1.98,
        beta=0.02,
        validation_count=0,
        invalidation_count=0,
        application_count=0,
    )
    defaults.update(overrides)
    return Memory(**defaults)


# ── confidence.py helpers ──────────────────────────────────────────────


def test_confidence_from_posterior_is_the_alpha_beta_mean():
    m = Memory(type=MemoryType.PATTERN.value, title="t", content="c",
               alpha=3.0, beta=1.0)
    assert abs(confidence_from_posterior(m) - 0.75) < 1e-9


def test_confidence_from_posterior_clamped():
    m = Memory(type=MemoryType.PATTERN.value, title="t", content="c",
               alpha=1000.0, beta=0.001)
    assert confidence_from_posterior(m) <= 0.99
    m2 = Memory(type=MemoryType.PATTERN.value, title="t", content="c",
                alpha=0.001, beta=1000.0)
    assert confidence_from_posterior(m2) >= 0.01


def test_is_unseeded_prior_true_for_corrupted_import_row():
    m = _corrupted_import_memory()
    assert is_unseeded_prior(m)


def test_is_unseeded_prior_false_once_real_evidence_exists():
    m = _corrupted_import_memory(validation_count=1)
    assert not is_unseeded_prior(m)
    m2 = _corrupted_import_memory(invalidation_count=1)
    assert not is_unseeded_prior(m2)


def test_is_unseeded_prior_false_for_cluster_seeded_memory():
    """A legitimately size-scaled cluster seed (alpha+beta = n + 2, n large)
    must NOT be mistaken for a corrupted zero-evidence prior."""
    m = Memory(type=MemoryType.PATTERN.value, title="Cluster topic",
               content="Recurs across many imported conversations.",
               source_type="import")
    seed_confidence_evidence(m, confidence=0.65, evidence=10)
    assert not is_unseeded_prior(m)


def test_seed_zero_evidence_prior_matches_posterior_mean():
    m = Memory(type=MemoryType.PATTERN.value, title="t", content="c")
    seed_zero_evidence_prior(m, 0.3)
    assert abs(confidence_from_posterior(m) - 0.3) < 1e-6
    assert m.confidence_score == 0.3


# ── engine/recalibrate.py ──────────────────────────────────────────────


def test_dry_run_does_not_write(session):
    bad = _corrupted_import_memory()
    session.add(bad)
    session.commit()
    bad_id = bad.id

    result = run_recalibration(session, apply=False)

    assert result.reset_priors == 1
    assert result.applied is False

    # Nothing was persisted — reload fresh from the DB.
    session.expire_all()
    reloaded = session.get(Memory, bad_id)
    assert reloaded.confidence_score == 0.99
    assert reloaded.alpha == 1.98
    assert reloaded.beta == 0.02
    assert session.query(AuditEvent).filter_by(action=ACTION_RECALIBRATE).count() == 0


def test_apply_resets_corrupted_import_prior_to_honest_value(session):
    bad = _corrupted_import_memory()
    session.add(bad)
    session.commit()
    bad_id = bad.id

    result = run_recalibration(session, apply=True)

    assert result.reset_priors == 1
    assert result.applied is True

    session.expire_all()
    reloaded = session.get(Memory, bad_id)
    honest = 0.5 * SOURCE_MULTIPLIERS["import"]
    assert abs(reloaded.confidence_score - honest) < 1e-6
    assert abs(confidence_from_posterior(reloaded) - honest) < 1e-6
    # Evidence counters are untouched — this is a books-correction, not a
    # validation event.
    assert reloaded.validation_count == 0
    assert reloaded.invalidation_count == 0
    # One audit row recorded the correction.
    events = session.query(AuditEvent).filter_by(
        action=ACTION_RECALIBRATE, memory_id=bad_id,
    ).all()
    assert len(events) == 1


def test_apply_leaves_real_evidence_rows_alone(session):
    """A memory validated the honest way (real alpha growth) must not be
    reset — only its zero-evidence siblings are corrupted."""
    good = Memory(
        type=MemoryType.PATTERN.value,
        title="Genuinely validated pattern",
        content="Confirmed across three projects.",
        source_type="import",
        maturity=MaturityLevel.VALIDATED.value,
        alpha=6.5, beta=1.5,
        confidence_score=6.5 / 8.0,
        validation_count=3,
        project_count=3,
    )
    session.add(good)
    session.commit()
    good_id = good.id

    result = run_recalibration(session, apply=True)

    assert result.reset_priors == 0
    session.expire_all()
    reloaded = session.get(Memory, good_id)
    assert abs(reloaded.confidence_score - 6.5 / 8.0) < 1e-6
    assert reloaded.alpha == 6.5
    assert reloaded.beta == 1.5


def test_apply_leaves_legitimate_cluster_seed_alone(session):
    """A consolidated-cluster memory's size-scaled head start (encoded in
    alpha/beta) is a real, if soft, signal — recalibrate must NOT flatten
    it back to the generic 0.5*multiplier baseline (i.e. it must not be
    treated as a corrupted zero-evidence prior).

    Its confidence_score MAY still be realigned to match alpha/beta exactly
    (``seed_confidence_evidence``'s own ``α = conf·n + 1`` seed is only an
    approximation of the posterior mean, same as legacy backfill) — that is
    the "confidence_score always derives from the posterior" invariant
    working as intended, not a regression.
    """
    cluster = Memory(
        type=MemoryType.PATTERN.value,
        title="Recurring topic across 20 conversations",
        content="Consolidated cluster memory.",
        source_type="import",
        maturity=MaturityLevel.HYPOTHESIS.value,
    )
    seed_confidence_evidence(cluster, confidence=0.68, evidence=20)
    session.add(cluster)
    session.commit()
    cluster_id = cluster.id
    before_alpha, before_beta = cluster.alpha, cluster.beta

    result = run_recalibration(session, apply=True)

    assert result.reset_priors == 0
    session.expire_all()
    reloaded = session.get(Memory, cluster_id)
    # alpha/beta — the real evidence-scaled signal — are untouched.
    assert reloaded.alpha == before_alpha
    assert reloaded.beta == before_beta
    # confidence_score now matches alpha/beta exactly (it drifted slightly
    # from the seed's own approximation, which recalibrate corrects).
    assert abs(reloaded.confidence_score - before_alpha / (before_alpha + before_beta)) < 1e-9


def test_rederives_confidence_score_drifted_from_posterior(session):
    """A row whose confidence_score disagrees with alpha/beta (but is not a
    zero-evidence corrupted prior — it has real validations) still gets
    its confidence_score realigned to the posterior mean."""
    drifted = Memory(
        type=MemoryType.PATTERN.value,
        title="Drifted confidence row",
        content="alpha/beta say one thing, confidence_score says another.",
        source_type="human",
        maturity=MaturityLevel.TESTED.value,
        alpha=4.0, beta=1.0,          # posterior mean = 0.8
        confidence_score=0.42,        # deliberately wrong
        validation_count=2,
    )
    session.add(drifted)
    session.commit()
    drifted_id = drifted.id

    result = run_recalibration(session, apply=True)

    assert result.rederived == 1
    assert result.reset_priors == 0
    session.expire_all()
    reloaded = session.get(Memory, drifted_id)
    assert abs(reloaded.confidence_score - 0.8) < 1e-6


def test_histogram_before_after_reflects_the_fix(session):
    for _ in range(3):
        session.add(_corrupted_import_memory())
    session.add(Memory(
        type=MemoryType.PATTERN.value, title="fine", content="already honest",
        source_type="human", alpha=1.2, beta=0.8, confidence_score=0.6,
    ))
    session.commit()

    result = run_recalibration(session, apply=True)

    assert result.zero_evidence_high_conf_before == 3
    assert result.zero_evidence_high_conf_after == 0
    assert sum(result.before_histogram.values()) == 4
    assert sum(result.after_histogram.values()) == 4
    # The 3 corrupted rows move out of the top bucket.
    assert result.before_histogram["0.95-1.00"] == 3
    assert result.after_histogram["0.95-1.00"] == 0


def test_apply_commits_dry_run_rolls_back(session):
    bad = _corrupted_import_memory()
    session.add(bad)
    session.commit()

    run_recalibration(session, apply=False)
    # A dry run must leave the session clean enough that a subsequent
    # apply still sees the original (unwritten) values.
    result = run_recalibration(session, apply=True)
    assert result.reset_priors == 1


# ── CLI surface ─────────────────────────────────────────────────────────


def _patch_db(tmp_path):
    from memee import config

    db_path = tmp_path / "recalibrate.db"
    config.settings = config.Settings(db_path=db_path)
    return db_path


def test_cli_recalibrate_dry_run_then_apply(tmp_path):
    from memee.cli import cli
    from memee.storage.database import get_engine, get_session, init_db

    db_path = _patch_db(tmp_path)
    runner = CliRunner()
    assert runner.invoke(cli, ["init"]).exit_code == 0

    engine = init_db(get_engine(db_path))
    session = get_session(engine)
    session.add(_corrupted_import_memory())
    session.commit()
    session.close()

    dry = runner.invoke(cli, ["recalibrate"])
    assert dry.exit_code == 0, dry.output
    assert "preview" in dry.output
    assert "Priors reset:          1" in dry.output

    session = get_session(engine)
    try:
        still_bad = session.query(Memory).filter_by(source_type="import").one()
        assert still_bad.confidence_score == 0.99
    finally:
        session.close()

    applied = runner.invoke(cli, ["recalibrate", "--apply"])
    assert applied.exit_code == 0, applied.output
    assert "APPLIED" in applied.output

    session = get_session(engine)
    try:
        fixed = session.query(Memory).filter_by(source_type="import").one()
        honest = 0.5 * SOURCE_MULTIPLIERS["import"]
        assert abs(fixed.confidence_score - honest) < 1e-6
        assert session.query(AuditEvent).filter_by(action=ACTION_RECALIBRATE).count() == 1
    finally:
        session.close()
