"""`memee export` writes a shareable file, so it must not dump other brains'
memories into it (loop iter 8 grep-audit).
"""

from __future__ import annotations

from memee.engine.export import export_memories
from memee.storage.models import MaturityLevel, Memory, MemoryType


def test_export_is_brain_scoped(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()
    session.add_all([
        Memory(type=MemoryType.PATTERN.value, title="Work brain export rule",
               content="a work body here", tags=["a"], brain_id="work",
               maturity=MaturityLevel.CANON.value),
        Memory(type=MemoryType.PATTERN.value, title="Home brain export rule",
               content="a home body here", tags=["a"], brain_id="home",
               maturity=MaturityLevel.CANON.value),
    ])
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    out = export_memories(session, fmt="md")
    assert "Work brain export rule" in out
    assert "Home brain export rule" not in out, "export leaked another brain"
