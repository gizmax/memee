"""Tests for auto-propagation's bookkeeping-tag fix and the link repair.

Root cause (found on a live store): ``engine.import_history.ensure_project``
tags every auto-created "project" (one per imported claude.ai/ChatGPT
conversation project) with ``["import", source]``, and the importer/
decompose tag memories with the matching provenance trail (``import``,
``import:<source>``, ``project``, ``project:<name>``, ``derived``). Before
this fix, ``propagate_memory`` treated that vocabulary as topical — any
memory that happened to also carry "import" as a literal tag (e.g. a Godot
"WAV import" lesson) got linked to every import-created project regardless
of subject, and a business/marketing memory's raw-case tags never matched a
project's already-lowercased expanded tags either.
"""

from __future__ import annotations


from memee.engine.propagation import (
    NON_TOPICAL_TAGS,
    _get_expanded_tags,
    audit_propagated_links,
    audit_project_link_spam,
    audit_provenance_over_linked,
    is_topical_tag,
    propagate_memory,
    repair_propagated_links,
    topical_tags,
)
from memee.storage.models import (
    AntiPattern,
    MaturityLevel,
    Memory,
    MemoryType,
    Project,
    ProjectMemory,
)


def _mk_project(session, org, *, name, tags=None, stack=None, path=None):
    p = Project(
        organization_id=org.id, name=name, path=path or f"/tmp/{name}",
        tags=tags or [], stack=stack or [],
    )
    session.add(p)
    session.commit()
    return p


def _mk_memory(session, *, title, content, tags, mtype=MemoryType.PATTERN.value,
                confidence=0.7, maturity=MaturityLevel.VALIDATED.value,
                severity=None):
    m = Memory(
        type=mtype, title=title, content=content, tags=tags,
        confidence_score=confidence, maturity=maturity, source_type="human",
        realm="professional",
    )
    session.add(m)
    session.flush()
    if mtype == MemoryType.ANTI_PATTERN.value and severity:
        session.add(AntiPattern(
            memory_id=m.id, severity=severity, trigger=title,
            consequence="for test",
        ))
    session.commit()
    return m


class TestTopicalTags:

    def test_drops_exact_bookkeeping_tags(self):
        assert topical_tags(["import", "claude", "contoso"]) == {"contoso"}

    def test_drops_prefixed_bookkeeping_tags(self):
        tags = ["import:chatgpt", "project:Contoso Brand", "project", "brand"]
        assert topical_tags(tags) == {"brand"}

    def test_lowercases(self):
        assert topical_tags(["Godot", "UI"]) == {"godot", "ui"}

    def test_all_bookkeeping_is_empty(self):
        assert topical_tags(["import", "claude", "derived", "consolidated"]) == set()

    def test_is_topical_tag_single(self):
        assert is_topical_tag("godot") is True
        assert is_topical_tag("import") is False
        assert is_topical_tag("import:chatgpt") is False
        assert is_topical_tag("project:Contoso Brand") is False
        assert is_topical_tag("") is False

    def test_non_topical_tags_frozenset_has_the_known_offenders(self):
        for t in ("import", "project", "derived", "claude", "chatgpt"):
            assert t in NON_TOPICAL_TAGS


class TestExpandedProjectTags:

    def test_bookkeeping_tags_dropped(self, session, org):
        proj = _mk_project(session, org, name="italie 2026", tags=["import", "claude"])
        assert _get_expanded_tags(proj) == set()

    def test_real_tags_and_stack_kept(self, session, org):
        proj = _mk_project(
            session, org, name="SilentUboat",
            tags=["import", "godot"], stack=["Godot"],
        )
        expanded = _get_expanded_tags(proj)
        assert "godot" in expanded
        assert "import" not in expanded


class TestPropagateMemory:

    def test_bookkeeping_only_overlap_does_not_propagate(self, session, org):
        """The exact live-DB shape: a SilentUboat engineering lesson that
        happens to use "import" as a literal domain tag (WAV import) must
        not link to a travel-planning project just because both carry
        "import"/"claude" for entirely different reasons."""
        travel = _mk_project(session, org, name="italie 2026", tags=["import", "claude"])
        m = _mk_memory(
            session,
            title="SilentUboat Godot WAV import defaults to compressed data",
            content="New WAV files imported by Godot 4.7.2 defaulted to "
                    "compress/mode=2 while runtime code derived loop frames "
                    "from PCM byte count.",
            tags=["SilentUboat", "Godot", "audio", "import"],
        )

        results = propagate_memory(session, m, projects=[travel])
        assert results == []
        assert session.query(ProjectMemory).filter_by(
            project_id=travel.id, memory_id=m.id,
        ).first() is None

    def test_real_topical_overlap_still_propagates(self, session, org):
        target = _mk_project(
            session, org, name="AnotherGodotGame", tags=["import", "claude", "godot"],
        )
        m = _mk_memory(
            session,
            title="Godot ScrollContainer content can paint over fixed UI",
            content="A tall dynamic panel without clip_contents enabled "
                    "paints over fixed chrome.",
            tags=["godot", "ui", "import"],
        )

        results = propagate_memory(session, m, projects=[target])
        assert len(results) == 1
        assert results[0]["project_id"] == target.id
        # Overlap tags reported are the topical ones, not the bookkeeping
        # tag that also happened to match.
        assert "import" not in results[0]["overlap_tags"]
        assert "godot" in results[0]["overlap_tags"]

    def test_case_mismatched_tags_still_match(self, session, org):
        """A memory tagged ``Godot``/``UI`` (raw case) against a project
        whose expanded tags are already lowercased must still overlap."""
        target = _mk_project(session, org, name="Game", tags=["Godot"])
        m = _mk_memory(
            session, title="Godot camera QA timing lesson",
            content="Snapshot after frame_post_draw, not process_frame.",
            tags=["Godot", "QA"],
        )
        results = propagate_memory(session, m, projects=[target])
        assert len(results) == 1

    def test_critical_anti_pattern_propagates_even_with_only_bookkeeping_tags(
        self, session, org
    ):
        """The pre-existing "critical spreads regardless" rule survives the
        bookkeeping-tag fix — it just no longer NEEDS a topical match."""
        target = _mk_project(session, org, name="AnyProject", tags=[])
        m = _mk_memory(
            session,
            title="Critical import-only-tagged anti-pattern",
            content="Trigger: X. Consequence: Y. Alternative: Z.",
            tags=["import"],
            mtype=MemoryType.ANTI_PATTERN.value,
            severity="critical",
        )
        session.refresh(m)
        results = propagate_memory(session, m, projects=[target])
        assert len(results) == 1
        assert results[0]["project_id"] == target.id


class TestRepairPropagatedLinks:

    def test_audit_finds_spurious_bookkeeping_only_link(self, session, org):
        travel = _mk_project(session, org, name="italie 2026", tags=["import", "claude"])
        m = _mk_memory(
            session, title="SilentUboat Godot WAV import lesson", content="x",
            tags=["SilentUboat", "Godot", "audio", "import"],
        )
        # Simulate the pre-fix propagator having already linked it.
        session.add(ProjectMemory(
            project_id=travel.id, memory_id=m.id, relevance_score=0.1667,
        ))
        session.commit()

        findings = audit_propagated_links(session)
        assert len(findings) == 1
        assert findings[0]["project_id"] == travel.id
        assert findings[0]["memory_id"] == m.id

    def test_audit_ignores_direct_own_project_link(self, session, org):
        """relevance_score == 1.0 (the memory's own source-project link,
        or a decompose part_of link) is never a repair candidate, even when
        its only shared tags are bookkeeping ones."""
        contoso = _mk_project(session, org, name="Contoso Brand", tags=["import", "claude"])
        m = _mk_memory(
            session, title="Contoso CX positioning goal", content="x",
            tags=["import:chatgpt", "project:Contoso Brand", "project", "import", "contoso"],
        )
        session.add(ProjectMemory(project_id=contoso.id, memory_id=m.id, relevance_score=1.0))
        session.commit()

        findings = audit_propagated_links(session)
        assert findings == []

    def test_audit_ignores_null_relevance_link(self, session, org):
        proj = _mk_project(session, org, name="P", tags=["import"])
        m = _mk_memory(session, title="Some memory with no relevance set",
                        content="x", tags=["import"])
        session.add(ProjectMemory(project_id=proj.id, memory_id=m.id, relevance_score=None))
        session.commit()
        assert audit_propagated_links(session) == []

    def test_audit_keeps_link_with_real_topical_overlap(self, session, org):
        game = _mk_project(session, org, name="AnotherGodotGame", tags=["import", "godot"])
        m = _mk_memory(session, title="Godot lesson", content="x",
                        tags=["godot", "import"])
        session.add(ProjectMemory(project_id=game.id, memory_id=m.id, relevance_score=0.5))
        session.commit()
        assert audit_propagated_links(session) == []

    def test_repair_dry_run_does_not_delete(self, session, org):
        travel = _mk_project(session, org, name="italie 2026", tags=["import", "claude"])
        m = _mk_memory(session, title="Godot WAV import lesson", content="x",
                        tags=["Godot", "audio", "import"])
        session.add(ProjectMemory(project_id=travel.id, memory_id=m.id, relevance_score=0.2))
        session.commit()

        stats = repair_propagated_links(session, dry_run=True)
        assert stats["found"] == 1
        assert stats["removed"] == 0
        assert session.query(ProjectMemory).filter_by(
            project_id=travel.id, memory_id=m.id,
        ).first() is not None

    def test_repair_apply_deletes_only_spurious_links(self, session, org):
        travel = _mk_project(session, org, name="italie 2026", tags=["import", "claude"])
        game = _mk_project(session, org, name="AnotherGodotGame", tags=["import", "godot"])
        spurious_target = _mk_memory(
            session, title="Godot WAV import lesson", content="x",
            tags=["Godot", "audio", "import"],
        )
        legit_target = _mk_memory(
            session, title="Godot UI lesson", content="y", tags=["godot", "import"],
        )
        own_project_link = _mk_memory(
            session, title="Contoso CX positioning goal", content="z",
            tags=["import", "contoso"],
        )
        session.add_all([
            ProjectMemory(project_id=travel.id, memory_id=spurious_target.id,
                          relevance_score=0.2),
            ProjectMemory(project_id=game.id, memory_id=legit_target.id,
                          relevance_score=0.5),
            ProjectMemory(project_id=travel.id, memory_id=own_project_link.id,
                          relevance_score=1.0),
        ])
        session.commit()

        stats = repair_propagated_links(session, dry_run=False)
        assert stats["removed"] == 1
        assert session.query(ProjectMemory).filter_by(
            project_id=travel.id, memory_id=spurious_target.id,
        ).first() is None
        # Legit topical link and the direct own-project link both survive.
        assert session.query(ProjectMemory).filter_by(
            project_id=game.id, memory_id=legit_target.id,
        ).first() is not None
        assert session.query(ProjectMemory).filter_by(
            project_id=travel.id, memory_id=own_project_link.id,
        ).first() is not None

    def test_repair_is_idempotent(self, session, org):
        travel = _mk_project(session, org, name="italie 2026", tags=["import", "claude"])
        m = _mk_memory(session, title="Godot WAV import lesson", content="x",
                        tags=["Godot", "audio", "import"])
        session.add(ProjectMemory(project_id=travel.id, memory_id=m.id, relevance_score=0.2))
        session.commit()

        first = repair_propagated_links(session, dry_run=False)
        second = repair_propagated_links(session, dry_run=False)
        assert first["removed"] == 1
        assert second["found"] == 0
        assert second["removed"] == 0

    def test_empty_store_is_a_noop(self, session, org):
        stats = repair_propagated_links(session, dry_run=False)
        assert stats == {"found": 0, "removed": 0, "dry_run": False, "links": []}


class TestProvenanceOverLinkRepair:
    """``engine.decompose._copy_project_links`` used to hand every atomic
    child every one of its "consolidated" parent's project links, with NO
    explicit ``relevance_score`` — which defaulted to 1.0 regardless of what
    the parent's link actually was. A parent that had (before the
    bookkeeping-tag fix) been propagated to every import-created project
    stamped that same over-linking onto every child, permanently, and
    indistinguishable from a real direct link by score alone. This is the
    live-DB shape: 23 decompose children each linked to all 12 import
    projects at relevance 1.0."""

    def test_finds_link_to_non_home_project_with_no_overlap(self, session, org):
        contoso = _mk_project(session, org, name="Contoso Polsko", tags=["import", "claude"])
        atl = _mk_project(session, org, name="ATL 360 kampaň", tags=["import", "claude"])
        child = _mk_memory(
            session,
            title="Trust pillar is critical for Italy and Poland",
            content="x",
            tags=["import:chatgpt", "project:Contoso Polsko", "project", "import", "derived"],
        )
        # The (buggy, pre-fix) decompose copy: linked to its true home AND
        # to an unrelated import-created project, both at relevance 1.0.
        session.add(ProjectMemory(project_id=contoso.id, memory_id=child.id, relevance_score=1.0))
        session.add(ProjectMemory(project_id=atl.id, memory_id=child.id, relevance_score=1.0))
        session.commit()

        findings = audit_provenance_over_linked(session)
        assert len(findings) == 1
        assert findings[0]["project_id"] == atl.id
        assert findings[0]["declared_home"] == "Contoso Polsko"

    def test_keeps_the_declared_home_link(self, session, org):
        contoso = _mk_project(session, org, name="Contoso Polsko", tags=["import"])
        child = _mk_memory(
            session, title="Trust pillar note", content="x",
            tags=["project:Contoso Polsko", "import", "derived"],
        )
        session.add(ProjectMemory(project_id=contoso.id, memory_id=child.id, relevance_score=1.0))
        session.commit()
        assert audit_provenance_over_linked(session) == []

    def test_keeps_link_with_genuine_topical_overlap(self, session, org):
        contoso = _mk_project(session, org, name="Contoso Polsko", tags=["import"])
        other_godot = _mk_project(session, org, name="AnotherGodotGame", tags=["import", "godot"])
        child = _mk_memory(
            session, title="A Godot lesson that also cites Contoso Polsko",
            content="x",
            tags=["project:Contoso Polsko", "import", "derived", "godot"],
        )
        session.add(ProjectMemory(project_id=contoso.id, memory_id=child.id, relevance_score=1.0))
        session.add(ProjectMemory(project_id=other_godot.id, memory_id=child.id, relevance_score=1.0))
        session.commit()
        # The godot link has real topical overlap independent of provenance.
        assert audit_provenance_over_linked(session) == []

    def test_ignores_memories_with_no_provenance_tag(self, session, org):
        proj_a = _mk_project(session, org, name="A", tags=["import"])
        proj_b = _mk_project(session, org, name="B", tags=["import"])
        m = _mk_memory(session, title="A hand-written memory, no project tag",
                        content="x", tags=["python"])
        session.add(ProjectMemory(project_id=proj_a.id, memory_id=m.id, relevance_score=1.0))
        session.add(ProjectMemory(project_id=proj_b.id, memory_id=m.id, relevance_score=1.0))
        session.commit()
        assert audit_provenance_over_linked(session) == []

    def test_repair_removes_provenance_over_links_via_the_main_entrypoint(
        self, session, org
    ):
        """``repair_propagated_links`` covers both patterns through one call
        (what the ``memee propagate-repair`` CLI command uses)."""
        home = _mk_project(session, org, name="Contoso Polsko", tags=["import"])
        spurious = _mk_project(session, org, name="ATL 360 kampaň", tags=["import"])
        child = _mk_memory(
            session, title="Trust pillar note", content="x",
            tags=["project:Contoso Polsko", "import", "derived"],
        )
        session.add(ProjectMemory(project_id=home.id, memory_id=child.id, relevance_score=1.0))
        session.add(ProjectMemory(project_id=spurious.id, memory_id=child.id, relevance_score=1.0))
        session.commit()

        stats = repair_propagated_links(session, dry_run=False)
        assert stats["removed"] == 1
        assert session.query(ProjectMemory).filter_by(
            project_id=home.id, memory_id=child.id,
        ).first() is not None
        assert session.query(ProjectMemory).filter_by(
            project_id=spurious.id, memory_id=child.id,
        ).first() is None

    def test_link_spam_union_deduplicates(self, session, org):
        """A link matched by both audits (rare, but possible) is only
        reported/removed once."""
        home = _mk_project(session, org, name="Contoso Polsko", tags=["import", "claude"])
        other = _mk_project(session, org, name="italie 2026", tags=["import", "claude"])
        child = _mk_memory(
            session, title="Trust pillar note", content="x",
            tags=["project:Contoso Polsko", "import", "derived"],
        )
        session.add(ProjectMemory(project_id=home.id, memory_id=child.id, relevance_score=1.0))
        # Fractional relevance AND a mismatched provenance tag — matches both.
        session.add(ProjectMemory(project_id=other.id, memory_id=child.id, relevance_score=0.2))
        session.commit()

        findings = audit_project_link_spam(session)
        assert len(findings) == 1
        assert findings[0]["project_id"] == other.id
