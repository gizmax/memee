"""Dream consolidation must respect the isolation boundaries and stay atomic
and idempotent (loop iter 5, agent M).

The nightly pass touches the whole corpus — connect, infer, fold, promote, age.
Before these fixes it: aged STAGED drafts up to canon; built connections across
brains and across the personal/professional realm boundary; committed
propagation mid-cycle (breaking the "one transaction" rollback guarantee); and
forged edges between two memories that shared only the ``needs-review``
maintenance tag (so run 2 differed from run 1).
"""

from __future__ import annotations

from memee.storage.models import (
    Memory,
    MemoryConnection,
    MemoryType,
    Project,
    ProjectMemory,
)
from memee.storage.staging import STATUS_STAGED


def _pair_ids(conn) -> set:
    return {conn.source_id, conn.target_id}


def test_aging_does_not_promote_a_staged_memory(session):
    """A staged draft with canon-qualifying evidence must NOT be aged to canon —
    it would arrive already-canon the moment it is committed."""
    from memee.engine.lifecycle import run_aging_cycle

    m = Memory(
        type=MemoryType.PATTERN.value,
        title="A staged canon-qualifying rule here",
        content="a body with enough content to matter",
        tags=["x"], status=STATUS_STAGED,
        confidence_score=0.95, validation_count=20, project_count=9, model_count=3,
    )
    session.add(m)
    session.commit()

    run_aging_cycle(session)
    session.commit()
    session.refresh(m)
    assert m.maturity != "canon", "aging promoted a staged draft to canon"


def test_auto_connect_does_not_bridge_brains(session, monkeypatch):
    from memee.engine.dream import _auto_connect
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()
    work = Memory(type=MemoryType.PATTERN.value, title="Work rule alpha beta",
                  content="c body", tags=["alpha", "beta"], brain_id="work")
    home = Memory(type=MemoryType.PATTERN.value, title="Home rule alpha beta",
                  content="c body", tags=["alpha", "beta"], brain_id="home")
    session.add_all([work, home])
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    _auto_connect(session)
    session.commit()

    for c in session.query(MemoryConnection).all():
        assert _pair_ids(c) != {work.id, home.id}, "dream bridged two brains"


def test_auto_connect_does_not_bridge_realms(session):
    from memee.engine.dream import _auto_connect

    pro = Memory(type=MemoryType.PATTERN.value, title="Professional rule alpha beta",
                 content="c body", tags=["alpha", "beta"], realm="professional")
    personal = Memory(type=MemoryType.PATTERN.value, title="Personal rule alpha beta",
                      content="c body", tags=["alpha", "beta"], realm="personal")
    session.add_all([pro, personal])
    session.commit()

    _auto_connect(session)
    session.commit()

    for c in session.query(MemoryConnection).all():
        assert _pair_ids(c) != {pro.id, personal.id}, "dream bridged two realms"


def test_needs_review_tag_does_not_forge_edges(session):
    """The maintenance flag must not count as a shared subject-tag — two weak
    memories sharing only one real tag plus 'needs-review' must stay unconnected
    (keeps dream idempotent)."""
    from memee.engine.dream import _auto_connect

    a = Memory(type=MemoryType.PATTERN.value, title="First weak memory here",
               content="c", tags=["alpha", "needs-review"])
    b = Memory(type=MemoryType.PATTERN.value, title="Second weak memory here",
               content="c", tags=["alpha", "needs-review"])
    session.add_all([a, b])
    session.commit()

    _auto_connect(session)
    session.commit()

    assert session.query(MemoryConnection).count() == 0, (
        "the needs-review maintenance tag forged a spurious edge"
    )


def test_propagation_rolls_back_when_a_later_dream_pass_fails(session, org, monkeypatch):
    """The whole cycle is one transaction: a failure after Phase 0 propagation
    must roll the propagation's ProjectMemory links back, not leave them."""
    import memee.engine.dream as dream

    proj = Project(organization_id=org.id, name="Proj", path="/tmp/p",
                   tags=["alpha", "beta"])
    session.add(proj)
    session.flush()
    for i in range(2):
        session.add(Memory(
            type=MemoryType.PATTERN.value,
            title=f"Rule number {i} alpha beta gamma",
            content="a body long enough to matter", tags=["alpha", "beta"],
            confidence_score=0.8, maturity="tested", organization_id=org.id,
        ))
    session.commit()
    before = session.query(ProjectMemory).count()

    monkeypatch.setattr(
        dream, "_count_well_connected_memories",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    try:
        dream.run_dream_cycle(session)
    except RuntimeError:
        pass
    session.rollback()

    assert session.query(ProjectMemory).count() == before, (
        "propagation committed mid-cycle — links survived a failed dream"
    )


def test_pass_over_decay_does_not_multi_count_across_runs(session):
    """A passed-over search event must decay a memory at most once — dream runs
    nightly and the 14-day window re-scan was re-decaying the same evidence ~14×,
    the mirror-image of acceptance learning which teaches once (loop iter 7)."""
    from memee.engine.dream import _decay_passed_over
    from memee.storage.models import SearchEvent, SearchRankingSnapshot

    accepted = Memory(type=MemoryType.PATTERN.value, title="The chosen memory here",
                      content="the one that got picked")
    victim = Memory(type=MemoryType.PATTERN.value, title="The ignored memory here",
                    content="shown repeatedly, never chosen", confidence_score=0.5)
    session.add_all([accepted, victim])
    session.commit()

    # 3 searches: each accepts `accepted`, each shows `victim` passed-over.
    for _ in range(3):
        ev = SearchEvent(query_text="q", returned_count=2,
                         top_memory_id=accepted.id, accepted_memory_id=accepted.id)
        session.add(ev)
        session.flush()
        session.add_all([
            SearchRankingSnapshot(event_id=ev.id, memory_id=accepted.id, rank=0),
            SearchRankingSnapshot(event_id=ev.id, memory_id=victim.id, rank=1),
        ])
    session.commit()

    _decay_passed_over(session)
    session.commit()
    session.refresh(victim)
    after_run1 = victim.confidence_score
    assert after_run1 < 0.5, "the ignored memory should decay once"

    _decay_passed_over(session)
    session.commit()
    session.refresh(victim)
    assert victim.confidence_score == after_run1, (
        "the same pass-over evidence decayed the memory again on a second run"
    )
