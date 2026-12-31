"""``engine.decompose`` — consolidated import blobs → atomic memories.

The importer folds a topic into one "consolidated" blob whose body is a
skeleton of sections (Key decisions / Key facts / Lessons from the LLM path,
Recurring themes / Representative conversations from the deterministic fold).
These tests pin the split, its idempotency, brain scoping, dry-run purity, the
gate's non-fatal rejections, the dream pass, and — the reason the module
exists — that the router no longer renders such a blob as a knowledge bullet.
"""

from __future__ import annotations

import pytest

from memee.engine.decompose import (
    CONSOLIDATED_TAG,
    DERIVED_TAG,
    INDEX_TAG,
    decompose_all,
    decompose_memory,
    find_consolidated,
    has_consolidated_skeleton,
    parse_consolidated,
)
from memee.storage.models import (
    AuditEvent,
    MaturityLevel,
    Memory,
    MemoryConnection,
    MemoryType,
)

DECISIONS = [
    "Contoso's CX positioning goal: when you say Contoso, CX must be in people's "
    "heads — the brand must be THE CX reference in beauty e-commerce",
    "Brand strategy rests on three pillars: Easy, Guidance and Beauty expertise, "
    "chosen over a price-led message because price wars erode margin",
    "Polish market launch communicates Guidance first, since local research "
    "showed curation is the strongest unmet need",
]

# The real shape produced by import_history._llm_synthesize_cluster merged
# with import_cluster.fold_cluster_content's theme/sample sections.
CONTOSO_BLOB = (
    'Consolidated topic "Contoso Brand" — synthesis of 107 conversations '
    "imported from history.\n"
    "\n"
    "Key decisions:\n"
    + "".join(f"- {d}\n" for d in DECISIONS)
    + "\n"
    "Recurring themes:\n"
    "- brand (×14)\n"
    "- contoso (×14)\n"
    "- ceps (×7)\n"
    "- příprava (×5)\n"
    "- voice (×4)\n"
    "- versus\n"
    "\n"
    "Representative conversations:\n"
    "- Contoso brand positioning workshop prep\n"
    "- Contoso vs Douglas: CX benchmark\n"
)

BLOB_TAGS = ["import", "import:chatgpt", CONSOLIDATED_TAG, "project:Contoso Brand"]


def _blob(session, *, title="Contoso Brand", content=CONTOSO_BLOB, tags=None, **kw):
    m = Memory(
        type=MemoryType.PATTERN.value,
        title=title,
        content=content,
        tags=list(tags if tags is not None else BLOB_TAGS),
        source_type="import",
        confidence_score=0.85,
        realm="professional",
        sensitivity="internal",
        **kw,
    )
    session.add(m)
    session.commit()
    return m


def _children(session, parent):
    return (
        session.query(Memory)
        .join(MemoryConnection, MemoryConnection.target_id == Memory.id)
        .filter(MemoryConnection.source_id == parent.id,
                MemoryConnection.relationship_type == "part_of")
        .all()
    )


# ── Parsing ──────────────────────────────────────────────────────────────────


def test_parse_keys_on_importer_markers():
    sections, label, n = parse_consolidated(CONTOSO_BLOB)
    assert label == "Contoso Brand" and n == 107
    assert [s[:20] for s in sections["Key decisions"]] == [d[:20] for d in DECISIONS]
    assert len(sections["Recurring themes"]) == 6
    assert len(sections["Representative conversations"]) == 2
    assert has_consolidated_skeleton(CONTOSO_BLOB)
    assert not has_consolidated_skeleton("Always set a timeout on HTTP calls.")


def test_fold_path_shape_is_recognised_but_yields_no_statements(session):
    """A deterministic-fold blob (themes + samples only) is consolidated but has
    nothing atomic in it — it is skipped, never split into theme 'memories'."""
    from memee.engine.import_cluster import fold_cluster_content

    body = fold_cluster_content(
        "Claude Code",
        [("openclaw model review", ""), ("openclaw sandcastle nvidia", ""),
         ("openclaw aplikace využití", "")],
        100,
    )
    blob = _blob(session, title="Claude Code", content=body,
                 tags=["import", "import:claude"])  # no explicit 'consolidated'
    assert blob in find_consolidated(session)
    res = decompose_memory(session, blob)
    assert res.skipped and "no atomic" in res.reason
    assert session.query(Memory).count() == 1


# ── The split ────────────────────────────────────────────────────────────────


def test_blob_splits_into_decision_children_and_parent_becomes_index(session, org):
    blob = _blob(session, organization_id=org.id)
    before_audit = session.query(AuditEvent).count()

    summary = decompose_all(session)
    session.commit()

    assert summary.blobs == 1 and summary.decomposed == 1 and summary.minted == 3
    kids = _children(session, blob)
    assert len(kids) == 3
    for k in kids:
        assert k.type == MemoryType.DECISION.value
        assert k.source_type == "import"
        assert k.realm == "professional" and k.sensitivity == "internal"
        assert k.brain_id == blob.brain_id
        assert k.organization_id == org.id
        assert k.status == "active"
        tags = set(k.tags or [])
        assert {"import:chatgpt", "project:Contoso Brand", DERIVED_TAG} <= tags
        assert CONSOLIDATED_TAG not in tags and INDEX_TAG not in tags
        assert "Origin: Contoso Brand, 107 conversations" in k.content
    titles = {k.title for k in kids}
    assert any(t.startswith("Contoso's CX positioning goal") for t in titles)

    # Themes never become memories (theme tags on children are fine).
    for m in session.query(Memory).all():
        assert "(×" not in m.title
        assert m.title.lower() not in {"brand", "contoso", "ceps"}
    # Only the strongest few themes ride along as tags, capped.
    theme_tags = set(kids[0].tags) & {"brand", "contoso", "ceps", "příprava", "voice", "versus"}
    assert theme_tags and len(theme_tags) <= 3 and "versus" not in theme_tags

    session.refresh(blob)
    assert INDEX_TAG in blob.tags and CONSOLIDATED_TAG in blob.tags
    assert blob.content.startswith("Decomposed into 3 atomic memories")
    for k in kids:
        assert f"[mem:{k.id[:8]}] {k.title}" in blob.content
    assert blob.confidence_score == pytest.approx(0.85)

    # Audited: 3 record events + 1 edit for the parent rewrite.
    events = session.query(AuditEvent).filter(AuditEvent.id > 0).all()
    assert len(events) - before_audit >= 4
    assert any(e.action == "edit" and e.memory_id == blob.id for e in events)


def test_children_inherit_only_home_project_links_at_the_correct_relevance(
    session, org
):
    """Regression for the live-DB "every import project holds all 32 import
    memories" finding: ``_copy_project_links`` used to copy EVERY one of a
    parent's project links onto every child, always at relevance 1.0
    (discarding whatever score the source link actually had). A parent that
    had been propagated to an unrelated project (fractional relevance —
    exactly what the bookkeeping-tag propagation bug produced) stamped that
    over-linking onto every child, permanently and indistinguishably from a
    real direct link.

    Fixed: only "home" links (``relevance_score`` None or 1.0) are copied,
    and the score is preserved rather than reset.
    """
    from memee.storage.models import Project, ProjectMemory

    blob = _blob(session, organization_id=org.id)
    home = Project(organization_id=org.id, name="Contoso Brand", path="/tmp/contoso")
    other = Project(organization_id=org.id, name="italie 2026", path="/tmp/italie")
    session.add_all([home, other])
    session.commit()
    # The blob's own source project (a direct/home link, no explicit score →
    # column default 1.0) plus a propagated link to an unrelated project
    # (fractional relevance — the shape a real ``propagate_memory`` call
    # writes).
    session.add(ProjectMemory(project_id=home.id, memory_id=blob.id))
    session.add(ProjectMemory(
        project_id=other.id, memory_id=blob.id, relevance_score=0.2,
    ))
    session.commit()

    decompose_all(session)
    session.commit()

    kids = _children(session, blob)
    assert len(kids) == 3
    for k in kids:
        links = (
            session.query(ProjectMemory)
            .filter(ProjectMemory.memory_id == k.id)
            .all()
        )
        project_ids = {link.project_id for link in links}
        # Only the home link was copied — the propagated one was not.
        assert project_ids == {home.id}
        assert links[0].relevance_score == 1.0


def test_rerun_is_idempotent(session):
    blob = _blob(session)
    decompose_all(session)
    session.commit()
    rows = session.query(Memory).count()
    edges = session.query(MemoryConnection).count()
    audits = session.query(AuditEvent).count()

    summary = decompose_all(session)
    session.commit()

    assert summary.blobs == 0  # index parents are not candidates any more
    assert session.query(Memory).count() == rows
    assert session.query(MemoryConnection).count() == edges
    assert session.query(AuditEvent).count() == audits

    # Even forced onto the index parent, nothing is minted twice.
    res = decompose_memory(session, blob)
    assert res.skipped and session.query(Memory).count() == rows


def test_partial_prior_run_does_not_duplicate_children(session):
    """A parent with part_of children but no ``index`` tag (a crashed earlier
    run) completes without re-minting the titles that already exist."""
    blob = _blob(session)
    decompose_all(session)
    session.commit()
    session.refresh(blob)
    blob.tags = [t for t in blob.tags if t != INDEX_TAG]
    blob.content = CONTOSO_BLOB
    session.commit()

    res = decompose_memory(session, blob)
    session.commit()
    assert res.minted == 0 and res.already_present == 3
    assert len(_children(session, blob)) == 3
    session.refresh(blob)
    assert INDEX_TAG in blob.tags


def test_other_brain_is_untouched(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    session.commit()
    foreign = _blob(session, brain_id="work")
    monkeypatch.delenv("MEMEE_BRAIN", raising=False)

    summary = decompose_all(session)
    session.commit()

    assert summary.blobs == 0
    session.refresh(foreign)
    assert INDEX_TAG not in foreign.tags and foreign.content == CONTOSO_BLOB
    assert session.query(MemoryConnection).count() == 0
    assert session.query(Memory).count() == 1


def test_staged_and_deprecated_blobs_are_not_candidates(session):
    _blob(session, status="staged")
    _blob(session, title="Contoso Brand (old)",
          maturity=MaturityLevel.DEPRECATED.value)
    assert find_consolidated(session) == []


def test_dry_run_writes_nothing(session):
    blob = _blob(session)
    rows = session.query(Memory).count()
    audits = session.query(AuditEvent).count()

    summary = decompose_all(session, dry_run=True)
    session.commit()

    assert summary.dry_run and summary.decomposed == 1
    res = summary.results[0]
    assert len(res.planned) == 3
    assert res.planned[0].memory_type == "decision"
    assert res.planned[0].title.startswith("Contoso's CX positioning goal")
    assert session.query(Memory).count() == rows
    assert session.query(AuditEvent).count() == audits
    assert session.query(MemoryConnection).count() == 0
    session.refresh(blob)
    assert INDEX_TAG not in blob.tags and blob.content == CONTOSO_BLOB


def test_gate_rejections_are_counted_not_fatal(session):
    body = (
        'Consolidated topic "Ops" — synthesis of 12 conversations imported '
        "from history.\n\nKey decisions:\n"
        "- Use X\n"                                   # title < 10 chars → gate rejects
        "- Deploy only from tagged releases, because hotfixes from branches "
        "twice shipped untested migrations\n"
    )
    blob = _blob(session, title="Ops — notes", content=body)
    summary = decompose_all(session)
    session.commit()

    assert summary.failed == 0
    res = summary.results[0]
    assert res.minted == 1 and res.rejected == 1
    session.refresh(blob)
    assert INDEX_TAG in blob.tags


def test_blob_error_rolls_back_only_that_blob(session, monkeypatch):
    import memee.engine.decompose as dec

    good = _blob(session, title="Contoso Brand")
    bad = _blob(session, title="Broken Topic",
                content=CONTOSO_BLOB.replace("Contoso Brand", "Broken Topic"))

    real = dec._child_content

    def boom(statement, parent, n_conv):
        if parent.id == bad.id:
            raise RuntimeError("synthetic failure")
        return real(statement, parent, n_conv)

    monkeypatch.setattr(dec, "_child_content", boom)
    summary = decompose_all(session)
    session.commit()

    assert summary.failed == 1 and summary.decomposed == 1
    assert len(_children(session, good)) == 3
    assert _children(session, bad) == []
    session.refresh(bad)
    assert INDEX_TAG not in bad.tags


def test_llm_failure_falls_back_to_heuristic(session, monkeypatch):
    import memee.engine.llm_extract as llm

    def down(*a, **k):
        raise llm.LLMError("endpoint down")

    monkeypatch.setattr(llm, "chat_completion", down)
    blob = _blob(session)
    res = decompose_memory(session, blob, use_llm=True)
    session.commit()
    assert not res.used_llm and res.minted == 3


def test_llm_statements_are_used_when_parseable(session, monkeypatch):
    import memee.engine.llm_extract as llm

    reply = ('{"decisions": ["Contoso positions on CX as its brand promise"], '
             '"facts": ["Contoso operates in 27 European markets"], '
             '"lessons": []}')
    monkeypatch.setattr(llm, "chat_completion", lambda *a, **k: reply)
    blob = _blob(session)
    res = decompose_memory(session, blob, use_llm=True)
    session.commit()
    assert res.used_llm and res.minted == 2
    types = {k.type for k in _children(session, blob)}
    assert types == {"decision", "pattern"}


# ── Router ───────────────────────────────────────────────────────────────────


def _briefing_env(session):
    """A blob that BM25 ranks first for the task, plus one atomic child.

    The child is a ``pattern`` (a "Key facts" child): Layer 1 renders only
    ``pattern`` rows as knowledge bullets — ``decision`` / ``lesson`` rows are
    search-reachable but not routed, a pre-existing router property.
    """
    blob = _blob(
        session,
        content=CONTOSO_BLOB + "\n\nRecurring themes:\n"
        + "".join(f"- product strategy positioning (×{n})\n" for n in range(9, 2, -1)),
    )
    child = Memory(
        type=MemoryType.PATTERN.value,
        title="Contoso's CX positioning goal: CX must be the brand's product strategy anchor",
        content="Contoso positions the brand on CX; product strategy and positioning "
                "work start from that promise.\n\nOrigin: Contoso Brand, 107 conversations.",
        tags=["import:chatgpt", "project:Contoso Brand", DERIVED_TAG],
        source_type="import", confidence_score=0.5, realm="professional",
        sensitivity="internal",
    )
    session.add(child)
    session.flush()
    session.add(MemoryConnection(source_id=blob.id, target_id=child.id,
                                 relationship_type="part_of", strength=1.0))
    session.commit()
    return blob, child


def test_router_hides_consolidated_blob_but_shows_child(session):
    from memee.engine.router import smart_briefing
    from memee.engine.search import search_memories

    blob, child = _briefing_env(session)
    task = "product strategy positioning"

    # Precondition: lexical search really does rank the blob first.
    hits = search_memories(session, task, limit=10, use_vectors=False)
    assert hits and hits[0]["memory"].id == blob.id

    out = smart_briefing(session, task=task, use_vectors=False)
    assert f"[mem:{blob.id[:8]}" not in out
    assert "Contoso Brand —" not in out
    assert f"[mem:{child.id[:8]}" in out


def test_router_hides_index_parent_too(session):
    from memee.engine.router import smart_briefing

    blob, child = _briefing_env(session)
    blob.tags = ["import", "import:chatgpt", INDEX_TAG, "project:Contoso Brand"]
    session.commit()
    out = smart_briefing(session, task="product strategy positioning", use_vectors=False)
    assert f"[mem:{blob.id[:8]}" not in out
    assert f"[mem:{child.id[:8]}" in out


# ── Dream ────────────────────────────────────────────────────────────────────


def test_dream_pass_decomposes_and_is_idempotent(session):
    from memee.engine.dream import _decompose_consolidated

    blob = _blob(session)
    stats = _decompose_consolidated(session)
    session.commit()
    assert stats["decomposed"] == 1 and stats["children"] == 3
    assert any(d.startswith("DECOMPOSE:") for d in stats["digest"])

    rows = session.query(Memory).count()
    stats2 = _decompose_consolidated(session)
    session.commit()
    assert stats2 == {"decomposed": 0, "children": 0, "digest": []}
    assert session.query(Memory).count() == rows
    assert len(_children(session, blob)) == 3


def test_dream_cycle_wires_the_pass(session, monkeypatch):
    from memee.engine.dream import run_dream_cycle

    monkeypatch.delenv("MEMEE_DREAM_LLM", raising=False)
    blob = _blob(session)
    stats = run_dream_cycle(session)
    assert stats["memories_decomposed"] == 1
    assert stats["decomposed_children"] == 3
    session.refresh(blob)
    assert INDEX_TAG in blob.tags

    stats2 = run_dream_cycle(session)
    assert stats2["memories_decomposed"] == 0
    assert len(_children(session, blob)) == 3


def test_dream_llm_flag(monkeypatch):
    from memee.engine.decompose import dream_llm_enabled

    monkeypatch.delenv("MEMEE_DREAM_LLM", raising=False)
    assert not dream_llm_enabled()
    monkeypatch.setenv("MEMEE_DREAM_LLM", "1")
    assert dream_llm_enabled()


# ── CLI ──────────────────────────────────────────────────────────────────────


def test_cli_dry_run_lists_children(session, db_engine, monkeypatch):
    import os
    from pathlib import Path

    from click.testing import CliRunner

    from memee import config
    from memee.cli import cli

    _blob(session)
    session.close()
    # ``init_db()`` reads the settings singleton, frozen at import; point it at
    # this test's DB (same pattern as test_provenance.py).
    monkeypatch.setattr(
        config, "settings", config.Settings(db_path=Path(os.environ["MEMEE_DB_PATH"])),
    )
    r = CliRunner().invoke(cli, ["decompose", "--dry-run"])
    assert r.exit_code == 0, r.output
    assert "would mint 3" in r.output
    assert "[decision] Contoso's CX positioning goal" in r.output
    assert "dry-run" in r.output


def test_title_cut_never_leaves_a_dangling_fragment():
    """Real-brain artefacts: a lead-in word before the cut, an open parenthesis."""
    from memee.engine.decompose import _title_from_statement

    t1 = _title_from_statement(
        "For the WebTop100/Vitapack crisis (awarded store's owner became problematic), "
        "the approach: distance the award from the owner without naming him publicly"
    )
    assert not t1.endswith("the approach")
    assert t1.count("(") == t1.count(")")
    assert t1.startswith("For the WebTop100/Vitapack crisis")

    t2 = _title_from_statement(
        "NTL's PR agency is Brightside (contact person for media is the founder's assistant, "
        "who coordinates all interview requests across the group)"
    )
    assert t2.count("(") == t2.count(")"), t2
    assert t2.startswith("NTL's PR agency is Brightside")

    # short statements are untouched
    assert _title_from_statement("NTL's founder does not speak to media.") == \
        "NTL's founder does not speak to media"


def test_decision_children_reach_the_briefing(session, tmp_path):
    """Regression: after decompose the Contoso blob's knowledge is ``decision``
    rows; Layer 1 rendered only ``pattern`` rows, so the briefing went blank."""
    from memee.engine.router import smart_briefing
    from memee.storage.models import Memory

    session.add(Memory(
        type="decision",
        title="CX measurement: post-purchase NPS overweights the last mile",
        content="Decided to add a mid-journey CX pulse because post-purchase NPS "
                "only measures delivery. Origin: Contoso Brand, 107 conversations.",
        tags=["contoso", "cx", "nps", "derived"],
        confidence_score=0.55,
    ))
    session.commit()
    brief = smart_briefing(session, str(tmp_path), task="Contoso CX positioning and NPS measurement",
                           token_budget=300)
    assert "post-purchase NPS" in brief, brief
