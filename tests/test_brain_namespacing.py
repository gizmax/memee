"""Wave 5.3: multi-brain namespacing.

Invariants:
  * the default brain is transparent — a DB that never sets ``MEMEE_BRAIN``
    behaves exactly as before (every row in, and read from, ``default``);
  * an explicit brain isolates — memories written under one brain are
    invisible to another, and vice-versa;
  * legacy rows (NULL ``brain_id``) read as the default brain.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from memee.engine.search import search_memories
from memee.storage.brains import current_brain_id, ensure_brain
from memee.storage.database import get_engine, get_session, init_db
from memee.storage.models import (
    DEFAULT_BRAIN_ID,
    Memory,
    brain_slug,
    current_brain_id as model_current_brain_id,
)


@pytest.fixture
def session(tmp_path):
    engine = init_db(get_engine(tmp_path / "brain.db"))
    s = get_session(engine)
    yield s
    s.close()


def _add(session, title, content, brain_id=None):
    kwargs = {}
    if brain_id is not None:
        kwargs["brain_id"] = brain_id
    m = Memory(type="pattern", title=title, content=content, **kwargs)
    session.add(m)
    session.commit()
    return m


def test_default_brain_id_resolution(monkeypatch):
    monkeypatch.delenv("MEMEE_BRAIN", raising=False)
    assert current_brain_id() == DEFAULT_BRAIN_ID
    assert model_current_brain_id() == DEFAULT_BRAIN_ID
    monkeypatch.setenv("MEMEE_BRAIN", "Client A / Work")
    assert current_brain_id() == brain_slug("Client A / Work") == "client-a-work"
    monkeypatch.setenv("MEMEE_BRAIN", "   ")
    assert current_brain_id() == DEFAULT_BRAIN_ID


def test_new_memory_defaults_to_active_brain(session, monkeypatch):
    monkeypatch.delenv("MEMEE_BRAIN", raising=False)
    m = _add(session, "default brain memory", "content about widgets")
    assert m.brain_id == DEFAULT_BRAIN_ID


def test_default_brain_is_transparent(session, monkeypatch):
    monkeypatch.delenv("MEMEE_BRAIN", raising=False)
    _add(session, "transparent widget pattern", "how to build widgets well")
    hits = search_memories(session, "widget")
    assert any("widget" in h["memory"].title for h in hits)


def test_explicit_brain_isolates(session):
    ensure_brain(session, "research")
    session.commit()
    default_m = _add(session, "default kafka tuning", "kafka defaults", DEFAULT_BRAIN_ID)
    research_m = _add(session, "research kafka tuning", "kafka research", "research")

    # Searching the research brain sees only the research memory.
    research_hits = search_memories(session, "kafka", brain_id="research")
    ids = {h["memory"].id for h in research_hits}
    assert research_m.id in ids
    assert default_m.id not in ids

    # Searching the default brain sees only the default memory.
    default_hits = search_memories(session, "kafka", brain_id=DEFAULT_BRAIN_ID)
    ids = {h["memory"].id for h in default_hits}
    assert default_m.id in ids
    assert research_m.id not in ids


def test_active_brain_env_scopes_search(session, monkeypatch):
    ensure_brain(session, "research")
    session.commit()
    _add(session, "default postgres note", "pg in default", DEFAULT_BRAIN_ID)
    research_m = _add(session, "research postgres note", "pg in research", "research")

    # With MEMEE_BRAIN=research and no explicit brain_id arg, search resolves
    # the active brain and isolates to it.
    monkeypatch.setenv("MEMEE_BRAIN", "research")
    hits = search_memories(session, "postgres")
    ids = {h["memory"].id for h in hits}
    assert research_m.id in ids
    assert all(h["memory"].brain_id == "research" for h in hits)


def test_legacy_null_brain_reads_as_default(session, monkeypatch):
    monkeypatch.delenv("MEMEE_BRAIN", raising=False)
    m = _add(session, "legacy memory row", "content of a legacy row")
    # Simulate a pre-migration / raw-insert row with NULL brain_id.
    session.execute(
        text("UPDATE memories SET brain_id = NULL WHERE id = :id"), {"id": m.id}
    )
    session.commit()
    hits = search_memories(session, "legacy", brain_id=DEFAULT_BRAIN_ID)
    assert m.id in {h["memory"].id for h in hits}


def test_staged_memories_are_brain_scoped(session, monkeypatch):
    """`stage list` / `stage commit --all` must never see or promote another
    brain's staged drafts (the cross-brain admin-write leak)."""
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.staging import STATUS_STAGED, staged_memories

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()

    work = Memory(type="pattern", title="work staged draft here",
                  content="a staged draft in the work brain", brain_id="work",
                  status=STATUS_STAGED)
    home = Memory(type="pattern", title="home staged draft here",
                  content="a staged draft in the home brain", brain_id="home",
                  status=STATUS_STAGED)
    session.add_all([work, home])
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "home")
    rows = active_brain(staged_memories(session.query(Memory))).all()
    ids = {m.id for m in rows}
    assert home.id in ids
    assert work.id not in ids, "another brain's staged draft leaked into the pen"


def test_briefing_footer_count_is_brain_scoped(session, monkeypatch):
    """An empty brain's brief must not advertise other brains' totals."""
    from memee.engine.router import smart_briefing

    ensure_brain(session, "work")
    session.commit()
    _add(session, "work knowledge one", "content in the work brain", "work")
    _add(session, "work knowledge two", "more content in work", "work")

    monkeypatch.setenv("MEMEE_BRAIN", "void")
    brief = smart_briefing(session, None, task="anything at all")
    assert "[0 memories" in brief, brief


def _add_canon(session, title, content, brain_id):
    from memee.storage.models import MaturityLevel

    m = Memory(type="pattern", title=title, content=content, brain_id=brain_id,
               maturity=MaturityLevel.CANON.value, confidence_score=0.9,
               realm="professional")
    session.add(m)
    session.commit()
    return m


def test_layer07_canon_recheck_is_brain_scoped(session, monkeypatch):
    """Layer 0.7 (canon re-verification) renders bodies into the brief and
    fires on every task — it must not surface another brain's canon."""
    from memee.engine.repetition import select_verify_candidates

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()
    work = _add_canon(session, "work brain canon rule", "SENTINELW body", "work")

    monkeypatch.setenv("MEMEE_BRAIN", "home")
    cands = select_verify_candidates(session, limit=10)
    assert work.id not in {c.id for c in cands}, "canon leaked across brains via L0.7"


def test_citation_resolve_is_brain_and_stage_scoped(session, monkeypatch):
    """A citation handle resolves only within the active brain and only to a
    circulating memory — never another brain's row, never a staged draft."""
    from memee.engine.citations import resolve
    from memee.storage.staging import STATUS_STAGED

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()
    work = _add(session, "work brain fact here", "a work-brain fact body", "work")
    staged = Memory(type="pattern", title="home staged draft here",
                    content="a staged home draft", brain_id="home",
                    status=STATUS_STAGED)
    session.add(staged)
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "home")
    assert resolve(session, work.id) is None, "resolved another brain's memory"
    assert resolve(session, staged.id) is None, "resolved a staged draft"

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    assert resolve(session, work.id) is not None, "same-brain handle must resolve"


# ── Dedup and contradiction flagging never cross a brain (HIGH-1) ─────────
#
# ``quality_gate._find_duplicate*`` is not a read — every caller MERGES the
# new body into the row it returns. An unscoped lookup therefore let a write
# in one brain rewrite a row in another (plus a revision and an audit event
# against it), and disclosed the other brain's contents as a "duplicate".


def _brains(session, monkeypatch, active="work", other="home"):
    from memee.storage.brains import ensure_brain

    ensure_brain(session, active)
    ensure_brain(session, other)
    session.commit()
    monkeypatch.setenv("MEMEE_BRAIN", active)


def test_dedup_never_matches_another_brains_memory(session, monkeypatch):
    from memee.engine.quality_gate import _find_duplicate, _invalidate_dedup_cache

    _brains(session, monkeypatch)
    foreign = Memory(
        type="pattern",
        title="Always confirm the payment terms in writing",
        content="the private brain's own rule about terms",
        tags=["invoicing"],
        brain_id="home",
    )
    session.add(foreign)
    session.commit()
    _invalidate_dedup_cache()

    dup, score = _find_duplicate(
        session,
        "Always confirm the payment terms in writing",
        "another note about the same thing",
        memory_type="pattern",
        tags=["invoicing"],
    )
    assert dup is None and score == 0.0

    # Control: the very same row, read from the brain that owns it, is found.
    monkeypatch.setenv("MEMEE_BRAIN", "home")
    _invalidate_dedup_cache()
    dup, score = _find_duplicate(
        session,
        "Always confirm the payment terms in writing",
        "another note about the same thing",
        memory_type="pattern",
        tags=["invoicing"],
    )
    assert dup is not None and dup.id == foreign.id


def test_recording_a_foreign_near_duplicate_writes_a_new_row(session, monkeypatch):
    """End to end: the foreign row must come out byte-identical."""
    from memee.engine.quality_gate import (
        _invalidate_dedup_cache,
        run_quality_gate,
    )

    _brains(session, monkeypatch)
    foreign = Memory(
        type="lesson",
        title="Always confirm the payment terms in writing",
        content="the private brain's own body, which must not be appended to",
        tags=["invoicing"],
        brain_id="home",
    )
    session.add(foreign)
    session.commit()
    before_content = foreign.content
    before_updated = foreign.updated_at
    _invalidate_dedup_cache()

    gate = run_quality_gate(
        session,
        "Always confirm the payment terms in writing",
        "A different body written in the work brain about the same practice.",
        ["invoicing"],
        "lesson",
        source="human",
    )
    assert gate.merged is False
    assert gate.merged_id is None
    assert gate.accepted is True

    session.refresh(foreign)
    assert foreign.content == before_content
    assert foreign.updated_at == before_updated


def test_contradiction_flagging_never_crosses_a_brain(session, monkeypatch):
    from memee.engine.quality_gate import flag_contradictions
    from memee.engine.tag_index import sync_memory_tags
    from memee.storage.models import MemoryConnection

    _brains(session, monkeypatch)
    foreign = Memory(
        type="pattern",
        title="Always use a timeout on outbound calls",
        content="every outbound call gets a timeout",
        tags=["net"],
        brain_id="home",
    )
    session.add(foreign)
    session.flush()
    sync_memory_tags(session, foreign)

    mine = Memory(
        type="pattern",
        title="Never use a timeout on outbound calls",
        content="the batch job must not time out",
        tags=["net"],
        brain_id="work",
    )
    session.add(mine)
    session.flush()
    sync_memory_tags(session, mine)
    session.commit()

    result = flag_contradictions(session, mine, commit=True)
    assert result["flagged"] is False
    assert result["counterpart_id"] is None
    assert mine.has_conflict is not True
    assert session.query(MemoryConnection).filter(
        MemoryConnection.relationship_type == "contradicts"
    ).count() == 0
