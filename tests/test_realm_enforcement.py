"""F1 — realm + sensitivity enforcement on the read / briefing / propagation /
delivery surfaces.

Agent A owns the write side (``storage.realms`` + the ``realm`` / ``sensitivity``
columns, tested in ``test_realms.py``). This file owns the *enforcement* half:
that a ``personal`` memory stays out of cross-agent reads and never leaves the
machine, that the sensitivity ceiling holds on sharing surfaces, that the brain
policy can opt personal back in, and that the brain-namespace leak the audit
flagged in propagation / predictive is closed. Backward compatibility (every
legacy row is professional / internal, so nothing is subtracted) is covered by
the whole existing suite continuing to pass.

Skips cleanly if ``storage.realms`` has not been merged yet, so this file can
land ahead of agent A without turning the suite red.
"""

from __future__ import annotations

import pytest

from memee.engine.realm_filter import REALMS_AVAILABLE

pytestmark = pytest.mark.skipif(
    not REALMS_AVAILABLE,
    reason="storage.realms (agent A) not merged yet — enforcement is a no-op",
)

from memee.engine.briefing import briefing
from memee.storage.models import (
    AntiPattern,
    Brain,
    DEFAULT_BRAIN_ID,
    MaturityLevel,
    Memory,
    MemoryType,
    Project,
    ProjectMemory,
)


def _mem(
    session,
    *,
    title,
    content="Detailed institutional content with enough length to pass.",
    realm="professional",
    sensitivity="internal",
    mtype=MemoryType.PATTERN.value,
    tags=None,
    confidence=0.9,
    maturity=MaturityLevel.CANON.value,
    brain_id=None,
    severity=None,
):
    m = Memory(
        type=mtype,
        title=title,
        content=content,
        tags=tags or [],
        confidence_score=confidence,
        maturity=maturity,
        realm=realm,
        sensitivity=sensitivity,
    )
    if brain_id is not None:
        m.brain_id = brain_id
    session.add(m)
    session.flush()
    if mtype == MemoryType.ANTI_PATTERN.value:
        session.add(
            AntiPattern(
                memory_id=m.id,
                severity=severity or "critical",
                trigger="when the trigger condition holds",
                consequence="a bad consequence follows",
                alternative="do the safe thing instead",
            )
        )
        session.flush()
    return m


def _set_personal_sharing(session, on: bool, brain_id: str = DEFAULT_BRAIN_ID):
    """Flip the per-brain policy switch that shares the personal realm."""
    brain = session.get(Brain, brain_id)
    assert brain is not None, "default brain row must exist after init_db"
    brain.policy = {"sharing": {"personal": on}}
    session.commit()


# ── search.py ─────────────────────────────────────────────────────────────


def test_search_hides_personal_by_default(session):
    _mem(session, title="Kafka retention window professional", tags=["kafka"])
    _mem(
        session,
        title="Kafka retention window personal note",
        realm="personal",
        tags=["kafka"],
    )
    session.commit()

    from memee.engine.search import search_memories

    titles = [r["memory"].title for r in search_memories(session, "Kafka retention")]
    assert any("professional" in t for t in titles)
    assert not any("personal" in t for t in titles)


def test_search_include_personal_flag(session):
    _mem(session, title="Redis eviction professional", tags=["redis"])
    _mem(session, title="Redis eviction personal", realm="personal", tags=["redis"])
    session.commit()

    from memee.engine.search import search_memories

    titles = [
        r["memory"].title
        for r in search_memories(session, "Redis eviction", include_personal=True)
    ]
    assert any("professional" in t for t in titles)
    assert any("personal" in t for t in titles)


def test_search_personal_visible_when_policy_opts_in(session):
    _mem(session, title="Nomad scheduling personal", realm="personal", tags=["nomad"])
    session.commit()

    from memee.engine.search import search_memories

    assert search_memories(session, "Nomad scheduling") == [] or not any(
        "personal" in r["memory"].title
        for r in search_memories(session, "Nomad scheduling")
    )

    _set_personal_sharing(session, True)
    titles = [r["memory"].title for r in search_memories(session, "Nomad scheduling")]
    assert any("personal" in t for t in titles)


def test_search_owner_sees_confidential_but_ceiling_hides_it(session):
    _mem(
        session,
        title="Grafana dashboards confidential",
        sensitivity="confidential",
        tags=["grafana"],
    )
    session.commit()

    from memee.engine.search import search_memories

    # Owner-facing default (no ceiling) still finds the confidential row.
    owner = [r["memory"].title for r in search_memories(session, "Grafana dashboards")]
    assert any("confidential" in t for t in owner)

    # A cross-agent caller passing max_sensitivity='internal' does not.
    shared = [
        r["memory"].title
        for r in search_memories(
            session, "Grafana dashboards", max_sensitivity="internal"
        )
    ]
    assert not any("confidential" in t for t in shared)


# ── router.py (smart briefing) ──────────────────────────────────────────────


def test_smart_briefing_excludes_personal_critical_ap(session):
    _mem(
        session,
        title="Never log tokens professional",
        mtype=MemoryType.ANTI_PATTERN.value,
        severity="critical",
        maturity=MaturityLevel.VALIDATED.value,
        tags=["security"],
    )
    _mem(
        session,
        title="Personal diary anti pattern",
        realm="personal",
        mtype=MemoryType.ANTI_PATTERN.value,
        severity="critical",
        maturity=MaturityLevel.VALIDATED.value,
        tags=["security"],
    )
    session.commit()

    from memee.engine.router import smart_briefing

    text = smart_briefing(session, task="handle security tokens")
    assert "Never log tokens professional" in text
    assert "Personal diary" not in text


def test_smart_briefing_layer1_excludes_personal_pattern(session):
    _mem(session, title="Idempotent webhooks professional", tags=["webhooks"])
    _mem(
        session,
        title="Idempotent webhooks personal",
        realm="personal",
        tags=["webhooks"],
    )
    session.commit()

    from memee.engine.router import smart_briefing

    text = smart_briefing(session, task="design idempotent webhooks")
    assert "personal" not in text.lower() or "Idempotent webhooks personal" not in text


# ── briefing.py ─────────────────────────────────────────────────────────────


def test_briefing_hand_built_queries_exclude_personal(session):
    _mem(
        session,
        title="Circuit breaker professional",
        mtype=MemoryType.PATTERN.value,
        maturity=MaturityLevel.CANON.value,
        tags=["resilience"],
    )
    _mem(
        session,
        title="Circuit breaker personal",
        realm="personal",
        mtype=MemoryType.PATTERN.value,
        maturity=MaturityLevel.CANON.value,
        tags=["resilience"],
    )
    session.commit()

    # No task_description → exercises the hand-built pattern_q branch.
    text = briefing(session)
    assert "Circuit breaker professional" in text
    assert "Circuit breaker personal" not in text


# ── propagation.py ──────────────────────────────────────────────────────────


@pytest.fixture
def proj(session, org):
    p = Project(
        organization_id=org.id,
        name="svc",
        path="/proj/svc",
        stack=["Python"],
        tags=["python", "api"],
    )
    session.add(p)
    session.commit()
    return p


def test_personal_never_propagates(session, proj):
    prof = _mem(
        session,
        title="Retry with jitter professional",
        maturity=MaturityLevel.VALIDATED.value,
        confidence=0.8,
        tags=["python", "api"],
    )
    personal = _mem(
        session,
        title="Retry with jitter personal",
        realm="personal",
        maturity=MaturityLevel.VALIDATED.value,
        confidence=0.8,
        tags=["python", "api"],
    )
    session.commit()

    from memee.engine.propagation import run_propagation_cycle

    run_propagation_cycle(session)

    linked = {
        pm.memory_id
        for pm in session.query(ProjectMemory)
        .filter(ProjectMemory.project_id == proj.id)
        .all()
    }
    assert prof.id in linked
    assert personal.id not in linked


def test_propagation_respects_brain_namespace(session, proj):
    """Audit item 4: propagation used to ignore the brain namespace."""
    from memee.storage.brains import ensure_brain

    other = ensure_brain(session, "beta-brain")
    session.commit()

    here = _mem(
        session,
        title="Bulkhead here",
        maturity=MaturityLevel.VALIDATED.value,
        confidence=0.8,
        tags=["python", "api"],
    )
    elsewhere = _mem(
        session,
        title="Bulkhead elsewhere",
        maturity=MaturityLevel.VALIDATED.value,
        confidence=0.8,
        tags=["python", "api"],
        brain_id=other,
    )
    session.commit()

    from memee.engine.propagation import run_propagation_cycle

    run_propagation_cycle(session)  # active brain = default

    linked = {
        pm.memory_id
        for pm in session.query(ProjectMemory)
        .filter(ProjectMemory.project_id == proj.id)
        .all()
    }
    assert here.id in linked
    assert elsewhere.id not in linked


# ── predictive.py ───────────────────────────────────────────────────────────


def test_predictive_excludes_personal_critical(session, proj):
    prof = _mem(
        session,
        title="SQL injection professional",
        mtype=MemoryType.ANTI_PATTERN.value,
        severity="critical",
        maturity=MaturityLevel.VALIDATED.value,
        confidence=0.8,
        tags=["python", "api"],
    )
    personal = _mem(
        session,
        title="SQL injection personal",
        realm="personal",
        mtype=MemoryType.ANTI_PATTERN.value,
        severity="critical",
        maturity=MaturityLevel.VALIDATED.value,
        confidence=0.8,
        tags=["python", "api"],
    )
    session.commit()

    from memee.engine.predictive import scan_project_for_warnings

    ids = {w["memory_id"] for w in scan_project_for_warnings(session, proj)}
    assert prof.id in ids
    assert personal.id not in ids


# ── delivery: cmam.py ───────────────────────────────────────────────────────


def test_cmam_eligibility_gates_realm_and_sensitivity(session):
    from memee.adapters.cmam import is_eligible_for_cmam, iter_eligible_memories

    prof = _mem(session, title="Canon professional export", tags=["x"])
    personal = _mem(
        session, title="Canon personal export", realm="personal", tags=["x"]
    )
    secret = _mem(
        session,
        title="Canon secret export",
        sensitivity="secret",
        tags=["x"],
    )
    session.commit()

    assert is_eligible_for_cmam(prof) is True
    assert is_eligible_for_cmam(personal) is False
    assert is_eligible_for_cmam(secret) is False

    ids = {m.id for m in iter_eligible_memories(session)}
    assert prof.id in ids
    assert personal.id not in ids
    assert secret.id not in ids


# ── delivery: packs.py ──────────────────────────────────────────────────────


def test_pack_export_excludes_personal_and_sensitive(session):
    from memee.engine.packs import _select_export_memories

    prof = _mem(
        session, title="Exportable professional", maturity=MaturityLevel.CANON.value
    )
    personal = _mem(
        session,
        title="Exportable personal",
        realm="personal",
        maturity=MaturityLevel.CANON.value,
    )
    confidential = _mem(
        session,
        title="Exportable confidential",
        sensitivity="confidential",
        maturity=MaturityLevel.CANON.value,
    )
    session.commit()

    ids = {m.id for m in _select_export_memories(session)}
    assert prof.id in ids
    assert personal.id not in ids
    assert confidential.id not in ids
