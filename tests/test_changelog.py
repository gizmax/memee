"""The weekly changelog counts only in-circulation, active-brain knowledge.

Before the fix (loop iter 8, agent X) generate_changelog queried Memory with no
staging and no brain filter, so staged drafts and other brains' rows were counted
as "changed this week" — inflating the new/total/canon figures a team reads.
"""

from __future__ import annotations

from memee.engine.changelog import generate_changelog
from memee.storage.models import MaturityLevel, Memory, MemoryType
from memee.storage.staging import STATUS_STAGED


def _mem(title, **kw):
    kw.setdefault("maturity", MaturityLevel.VALIDATED.value)
    return Memory(type=MemoryType.PATTERN.value, title=title,
                  content="a body long enough to matter", tags=["a"], **kw)


def test_changelog_excludes_staged_and_other_brains(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    monkeypatch.delenv("MEMEE_BRAIN", raising=False)  # default brain active
    ensure_brain(session, "other")
    session.commit()

    session.add_all([
        _mem("Active default-brain memory one"),
        _mem("A staged draft not circulating", status=STATUS_STAGED),
        _mem("Another brain's memory", brain_id="other"),
    ])
    session.commit()

    cl = generate_changelog(session, days=7)
    # Only the one active default-brain memory counts as new / total.
    assert cl["total_memories"] == 1, cl
    assert cl["total_new"] == 1, cl
    titles = {m["title"] for m in cl["details"]["learned"]}
    assert titles == {"Active default-brain memory one"}, titles


def test_changelog_empty_db_is_all_zeros(session):
    cl = generate_changelog(session, days=7)
    assert cl["total_memories"] == 0
    assert cl["canon_count"] == 0
    assert cl["total_new"] == 0
