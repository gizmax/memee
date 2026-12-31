"""Chronically ineffective warnings: violated again and again, task always
fine, never a mistake -> demoted once and flagged for review, never deleted."""

from __future__ import annotations

from memee.engine.dream import INEFFECTIVE_TAG, _flag_ineffective_warnings
from memee.engine.impact import ImpactEvent, ImpactType
from memee.storage.models import AntiPattern, Memory, MemoryType


def _ap(session, title="Never poke the thing in the wrong way"):
    mem = Memory(
        type=MemoryType.ANTI_PATTERN.value, title=title,
        content="Trigger: poking.\nConsequence: breaks.", tags=["x"],
    )
    session.add(mem)
    session.flush()
    session.add(AntiPattern(
        memory_id=mem.id, severity="high", trigger="poking",
        consequence="breaks",
    ))
    session.commit()
    return mem


def _events(session, mem, kind, n):
    for _ in range(n):
        session.add(ImpactEvent(memory_id=mem.id, impact_type=kind))
    session.commit()


def test_chronically_ineffective_warning_is_demoted_and_flagged(session):
    mem = _ap(session)
    before = mem.confidence_score
    _events(session, mem, ImpactType.WARNING_INEFFECTIVE.value, 5)

    stats = _flag_ineffective_warnings(session)
    session.commit()
    session.refresh(mem)

    assert stats["flagged"] == 1
    assert INEFFECTIVE_TAG in mem.tags
    assert mem.confidence_score < before
    assert mem.maturity != "deprecated"  # never deleted / deprecated here


def test_flagging_is_idempotent(session):
    mem = _ap(session)
    _events(session, mem, ImpactType.WARNING_INEFFECTIVE.value, 8)
    _flag_ineffective_warnings(session)
    session.commit()
    conf = session.get(Memory, mem.id).confidence_score
    again = _flag_ineffective_warnings(session)
    session.commit()
    assert again["flagged"] == 0
    assert session.get(Memory, mem.id).confidence_score == conf


def test_below_threshold_or_with_a_real_mistake_is_left_alone(session):
    few = _ap(session, "Never poke it with too few events seen")
    _events(session, few, ImpactType.WARNING_INEFFECTIVE.value, 4)
    hurt = _ap(session, "Never poke it when it really did hurt us")
    _events(session, hurt, ImpactType.WARNING_INEFFECTIVE.value, 9)
    _events(session, hurt, ImpactType.MISTAKE_MADE.value, 1)

    stats = _flag_ineffective_warnings(session)
    assert stats["flagged"] == 0
    assert INEFFECTIVE_TAG not in (session.get(Memory, few.id).tags or [])
    assert INEFFECTIVE_TAG not in (session.get(Memory, hurt.id).tags or [])


def test_flag_lifted_when_the_warning_later_proves_it_matters(session):
    mem = _ap(session)
    _events(session, mem, ImpactType.WARNING_INEFFECTIVE.value, 5)
    _flag_ineffective_warnings(session)
    session.commit()
    _events(session, mem, ImpactType.MISTAKE_AVOIDED.value, 1)
    stats = _flag_ineffective_warnings(session)
    session.commit()
    assert stats["unflagged"] == 1
    assert INEFFECTIVE_TAG not in session.get(Memory, mem.id).tags


def test_env_zero_disables(session, monkeypatch):
    monkeypatch.setenv("MEMEE_INEFFECTIVE_WARNING_MIN", "0")
    mem = _ap(session)
    _events(session, mem, ImpactType.WARNING_INEFFECTIVE.value, 20)
    assert _flag_ineffective_warnings(session)["flagged"] == 0
