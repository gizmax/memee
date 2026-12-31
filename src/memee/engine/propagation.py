"""Auto-Propagation: push validated patterns to matching-stack projects.

When a memory crosses a confidence threshold, find all projects whose
stack/tags overlap with the memory's tags and auto-link + validate.
This is the #1 impact feature (+68.8% Org IQ).
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from memee.storage.models import (
    MaturityLevel,
    Memory,
    MemoryType,
    Project,
    ProjectMemory,
)

# ── Bookkeeping / provenance tags ───────────────────────────────────────────
#
# ``engine.import_history`` tags every auto-created "project" (one per
# imported claude.ai/ChatGPT conversation project) with housekeeping
# vocabulary — ``ensure_project(..., tags=["import", source])`` — and tags
# every memory it writes (directly, or via ``engine.decompose``'s
# ``_child_tags``, which only strips ``consolidated``/``index``/
# ``needs-review``) with the matching provenance trail: ``import``,
# ``import:<source>``, ``project``, ``project:<name>``, ``derived``,
# ``consolidated``, ``noise``, ``auto-detected``.
#
# None of that is a *topic* — it says where the row came from, not what it is
# about. Treating it as a topical tag means any memory that happens to also
# carry the literal word "import" for a completely unrelated reason (e.g. a
# Godot lesson about *audio file* import) shares a tag with every single
# import-created project and gets linked to all of them — a travel-planning
# "italie 2026" project ends up holding Contoso PR crisis playbooks and a
# SilentUboat WAV-import gotcha alike. Filtering this vocabulary out of both
# sides of the overlap (project tags AND memory tags) before matching is the
# fix; the tags themselves are left on the rows because ``engine.decompose``
# and the importer's own provenance tracing (``_import_source``) still parse
# the ``import:<source>`` / ``project:<name>`` prefixes.
NON_TOPICAL_TAGS = frozenset({
    "import",
    "project",
    "derived",
    "consolidated",
    "index",
    "noise",
    "auto-detected",
    "needs-review",
    "claude",
    "chatgpt",
    "claude-code",
    "generic",
})

#: Tag *prefixes* that are provenance, not topic — ``import:chatgpt``,
#: ``project:Contoso Brand``.
NON_TOPICAL_TAG_PREFIXES: tuple[str, ...] = ("import:", "project:")


def is_topical_tag(tag: str) -> bool:
    """True for a tag that names a subject, not import/decompose bookkeeping."""
    t = (tag or "").strip().lower()
    if not t:
        return False
    if t in NON_TOPICAL_TAGS:
        return False
    return not t.startswith(NON_TOPICAL_TAG_PREFIXES)


def topical_tags(tags) -> set[str]:
    """Lowercased tag set with bookkeeping/provenance vocabulary filtered out.

    Case-insensitive on purpose: ``propagate_memory`` used to compare a
    memory's raw-case tags (``"Godot"``) against a project's already-
    lowercased expanded tags (``"godot"``) and silently missed the overlap —
    the same class of bug that let ``_semantic_dedup_pass`` (``engine.dream``)
    under-count tag overlap on a real cross-language duplicate pair.
    """
    return {t.strip().lower() for t in (tags or []) if is_topical_tag(t)}


def propagate_memory(
    session: Session,
    memory: Memory,
    min_tag_overlap: int = 1,
    *,
    projects: list | None = None,
    project_tag_cache: dict | None = None,
) -> list[dict]:
    """Push a single memory to all projects with matching tags.

    Returns list of {project_name, project_id, relevance_score} for each new link.

    R13 perf: when called from ``run_propagation_cycle`` we now pass the
    pre-loaded ``projects`` list and a shared ``project_tag_cache`` so we
    don't re-issue the ``session.query(Project).all()`` and recompute
    expanded tags per memory. Standalone callers see no change — both
    kwargs default to ``None`` and we recompute on demand.
    """
    if not memory.tags:
        return []

    # F1: personal never propagates cross-project (leak / MINJA vector), the
    # project realm is per-project, and above-ceiling sensitivity stays home.
    # Only professional, non-sensitive memories spread. Guards the standalone
    # entry too — ``run_propagation_cycle`` already filters in SQL.
    from memee.engine.realm_filter import (
        REALM_PROFESSIONAL,
        REALMS_AVAILABLE,
        memory_shareable,
    )

    if REALMS_AVAILABLE:
        realm = getattr(memory, "realm", None) or REALM_PROFESSIONAL
        if realm != REALM_PROFESSIONAL or not memory_shareable(
            memory, scope="all-agents"
        ):
            return []

    # Only *topical* tags decide relevance — see ``topical_tags``. A memory
    # whose only tags are import/decompose bookkeeping has nothing to match
    # on (``mem_tags`` empty); it still propagates as a critical anti-pattern
    # (below), same as the pre-existing "critical spreads regardless" rule.
    mem_tags = topical_tags(memory.tags)

    # Query DB for existing links (not just in-memory relationship)
    existing_proj_ids = {
        pm.project_id
        for pm in session.query(ProjectMemory)
        .filter(ProjectMemory.memory_id == memory.id)
        .all()
    }

    if projects is None:
        projects = session.query(Project).all()
    if project_tag_cache is None:
        project_tag_cache = {}

    propagated = []

    for proj in projects:
        if proj.id in existing_proj_ids:
            continue

        proj_tags = project_tag_cache.get(proj.id)
        if proj_tags is None:
            proj_tags = _get_expanded_tags(proj)
            project_tag_cache[proj.id] = proj_tags

        overlap = mem_tags & proj_tags

        # Critical anti-patterns propagate to ALL projects
        is_critical_ap = (
            memory.type == MemoryType.ANTI_PATTERN.value
            and memory.anti_pattern
            and memory.anti_pattern.severity == "critical"
        )

        if len(overlap) >= min_tag_overlap or is_critical_ap:
            relevance = len(overlap) / len(mem_tags | proj_tags) if (mem_tags | proj_tags) else 0.5

            # Link memory to project (linking ≠ validating)
            pm = ProjectMemory(
                project_id=proj.id,
                memory_id=memory.id,
                relevance_score=relevance,
            )
            session.add(pm)
            # Note: we do NOT call update_confidence here.
            # Propagation makes knowledge AVAILABLE, not VALIDATED.
            # Validation happens when an agent actually uses and confirms it.

            propagated.append({
                "project_name": proj.name,
                "project_id": proj.id,
                "relevance_score": round(relevance, 3),
                "overlap_tags": list(overlap),
            })

    return propagated


def run_propagation_cycle(
    session: Session,
    confidence_threshold: float = 0.55,
    min_tag_overlap: int = 1,
    max_propagations: int = 500,
    commit: bool = True,
) -> dict:
    """Run propagation across all eligible memories.

    Eligible: confidence >= threshold, not deprecated, has tags.

    Returns stats: {memories_checked, memories_propagated, total_new_links,
                    projects_reached}
    """
    from memee.engine.realm_filter import REALM_PROFESSIONAL, sharing_filters
    from memee.storage.brains import brain_clause
    from memee.storage.staging import active_clause

    # F1: only the professional realm propagates cross-project. Personal is
    # never spread (cross-context leak / MINJA vector), and the project realm
    # is per-project by definition, so both are excluded — the allow-list is
    # professional only, capped at the ``internal`` sensitivity ceiling.
    # Also add ``brain_clause()``: this path historically ignored the brain
    # namespace, leaking one brain's memories into another's projects (audit
    # docs/personal-memory-design.md item 4).
    eligible = (
        session.query(Memory)
        .filter(
            Memory.confidence_score >= confidence_threshold,
            Memory.maturity != MaturityLevel.DEPRECATED.value,
            # v2.4.21: a staged memory must not spread to other projects
            # before anyone has agreed it is true here.
            active_clause(),
            brain_clause(),
            *sharing_filters(session, realms=[REALM_PROFESSIONAL]),
            Memory.type.in_([
                MemoryType.PATTERN.value,
                MemoryType.LESSON.value,
                MemoryType.ANTI_PATTERN.value,
            ]),
        )
        .all()
    )

    stats = {
        "memories_checked": len(eligible),
        "memories_propagated": 0,
        "total_new_links": 0,
        "projects_reached": set(),
    }

    # R13 perf: pre-load projects + cache expanded tags ONCE for the whole
    # cycle. Old shape: per-memory ``Project.all()`` (1 query) + per-memory
    # × per-project ``_get_expanded_tags`` (cheap but repeated). At
    # 200 eligible × 30 projects this saved ~200 queries and ~6k tag
    # computations.
    projects = session.query(Project).all()
    project_tag_cache: dict = {}

    # Tag-index sync used to fire lazily inside ``propagate_memory``
    # (one COUNT per memory). Move it here so it runs at most once per
    # cycle for all eligible memories whose tag-index is empty.
    from memee.engine.tag_index import sync_memory_tags
    from memee.storage.models import MemoryTag

    eligible_ids = [m.id for m in eligible]
    if eligible_ids:
        already_indexed = {
            mid for (mid,) in session.query(MemoryTag.memory_id)
            .filter(MemoryTag.memory_id.in_(eligible_ids))
            .distinct()
            .all()
        }
        missing = [m for m in eligible if m.id not in already_indexed]
        for m in missing:
            sync_memory_tags(session, m)
        if missing:
            session.flush()

    total_links = 0
    for memory in eligible:
        if total_links >= max_propagations:
            break

        results = propagate_memory(
            session,
            memory,
            min_tag_overlap,
            projects=projects,
            project_tag_cache=project_tag_cache,
        )
        if results:
            stats["memories_propagated"] += 1
            stats["total_new_links"] += len(results)
            total_links += len(results)
            for r in results:
                stats["projects_reached"].add(r["project_id"])

    # ``commit=False`` lets a caller fold this into its own transaction — dream
    # runs the whole cycle under one BEGIN EXCLUSIVE and must not have it ended
    # here (a mid-cycle commit left a half-consolidated DB when a later pass
    # raised). Standalone `memee propagate` keeps the default commit.
    if commit:
        session.commit()
    else:
        session.flush()
    stats["projects_reached"] = len(stats["projects_reached"])
    return stats


# Stack → inferred domain tags
_STACK_TAG_MAP = {
    "sqlite": ["database"],
    "postgresql": ["database"],
    "postgres": ["database"],
    "mongodb": ["database"],
    "redis": ["database", "caching"],
    "mysql": ["database"],
    "fastapi": ["api", "async"],
    "flask": ["api", "web"],
    "django": ["api", "web"],
    "express": ["api"],
    "react": ["frontend"],
    "vue": ["frontend"],
    "angular": ["frontend"],
    "next.js": ["frontend", "api"],
    "tailwind": ["css", "frontend"],
    "swift": ["mobile"],
    "swiftui": ["mobile", "ui"],
    "kotlin": ["mobile"],
    "docker": ["devops", "deployment"],
    "terraform": ["devops", "infra"],
    "airflow": ["data", "etl"],
    "pandas": ["data"],
    "pydantic": ["validation", "api"],
    "sqlalchemy": ["database"],
    "pytest": ["testing", "quality"],
    "bandit": ["security"],
    "owasp": ["security"],
}


def _get_expanded_tags(proj: Project) -> set[str]:
    """Get project tags expanded with inferred domain tags from stack.

    ``proj.tags`` goes through :func:`topical_tags` — every import-created
    project (one per claude.ai/ChatGPT conversation "project") carries
    ``["import", source]``, and without this filter those two bookkeeping
    tags alone matched any memory that happened to also carry "import" or
    "claude"/"chatgpt" as a *literal* tag, linking it to every import
    project regardless of subject (see ``NON_TOPICAL_TAGS``). Stack-inferred
    tags are always topical (they name a real technology) and are kept
    as-is.
    """
    tags = set()
    for s in (proj.stack or []):
        s_lower = s.lower()
        tags.add(s_lower)
        for inferred in _STACK_TAG_MAP.get(s_lower, []):
            tags.add(inferred)
    tags |= topical_tags(proj.tags)
    return tags


# ── Repair: spurious links a bookkeeping-tag collision already created ──────
#
# The fix above stops *new* spurious links. It does nothing for links the old
# ``propagate_memory`` already wrote before this fix shipped — a live store
# can hold hundreds of ``ProjectMemory`` rows that exist only because a
# memory and a project both happened to carry "import" or "claude" as a tag.
#
# Identifying which rows to touch: a memory's *direct* import-time link (its
# own source project — ``import_history._record_memory_candidate``) never
# sets ``relevance_score`` from a tag-overlap fraction; it is left at the
# column default (``NULL``) or, for a decompose child's ``part_of`` parent
# link, explicitly 1.0. ``inherit_memories`` sets it to a stack-similarity
# score, which is a different (and legitimate) metric this repair must not
# second-guess. ``propagate_memory`` is the only writer that stores an
# ``overlap / union`` fraction, and — because ``overlap < union`` whenever
# the tag sets aren't identical — that fraction is essentially always < 1.0
# in practice. So: rows with ``relevance_score`` present and strictly below
# 1.0 are propagation's, and are the only ones this repair recomputes or
# removes. Rows with no score, or a score of exactly 1.0, are a memory's own
# project (or a decompose link) and are left alone unconditionally.
_REPAIR_RELEVANCE_CEILING = 1.0


def audit_propagated_links(session: Session) -> list[dict]:
    """Every propagation-origin ``ProjectMemory`` link whose *topical* tag
    overlap is now empty — i.e. it only ever existed because of a shared
    bookkeeping tag (``import``, ``claude``, …). Read-only; does not touch
    the database. See the module docstring above for how a propagation-
    origin row is identified.
    """
    findings: list[dict] = []
    rows = (
        session.query(ProjectMemory)
        .filter(
            ProjectMemory.relevance_score.isnot(None),
            ProjectMemory.relevance_score < _REPAIR_RELEVANCE_CEILING,
        )
        .all()
    )
    if not rows:
        return findings

    project_ids = {r.project_id for r in rows}
    memory_ids = {r.memory_id for r in rows}
    projects = {
        p.id: p
        for p in session.query(Project).filter(Project.id.in_(project_ids)).all()
    }
    memories = {
        m.id: m
        for m in session.query(Memory).filter(Memory.id.in_(memory_ids)).all()
    }
    proj_tag_cache: dict[str, set[str]] = {}

    for link in rows:
        proj = projects.get(link.project_id)
        mem = memories.get(link.memory_id)
        if proj is None or mem is None:
            continue  # dangling row — outside this repair's scope
        proj_tags = proj_tag_cache.get(proj.id)
        if proj_tags is None:
            proj_tags = _get_expanded_tags(proj)
            proj_tag_cache[proj.id] = proj_tags
        mem_tags = topical_tags(mem.tags)
        overlap = mem_tags & proj_tags
        if overlap:
            continue  # still topically relevant under the fixed rule — keep
        findings.append({
            "project_id": proj.id,
            "project_name": proj.name,
            "memory_id": mem.id,
            "memory_title": mem.title,
            "old_relevance_score": link.relevance_score,
            "raw_tag_overlap": sorted(
                set(t.lower() for t in (mem.tags or []))
                & set(t.lower() for t in (proj.tags or []))
            ),
            "reason": "bookkeeping_tag_overlap",
        })
    return findings


# ── Repair: decompose's over-broad copy of an already-spurious link ─────────
#
# ``engine.decompose._copy_project_links`` used to give every atomic child
# every ``ProjectMemory`` link its "consolidated" parent had, with NO
# ``relevance_score`` on the new row — which took the column default of
# ``1.0`` regardless of what the parent's link actually was. When the parent
# had already been propagated to every import-created project (the same
# bookkeeping-tag collision fixed above), every child inherited that same
# over-linking, permanently, and at relevance 1.0 — indistinguishable by
# score alone from a genuine direct link. ``_copy_project_links`` is fixed to
# preserve the score and skip non-home (propagated) links going forward; this
# audit finds what it already wrote before that fix.
#
# The signal that survives: the importer/decompose always tags a row with
# ``project:<name>`` — the ONE project it was actually written for (see
# ``decompose._child_tags``, ``import_history._record_memory_candidate``).
# A link to any OTHER project, with no topical tag overlap to justify it
# independently, is exactly the shape ``_copy_project_links`` produced.


def _provenance_home_project_name(tags) -> str | None:
    """The project name a memory's own ``project:<name>`` tag declares, if any."""
    for t in tags or []:
        if isinstance(t, str) and t.startswith("project:") and len(t) > len("project:"):
            return t[len("project:"):].strip()
    return None


def audit_provenance_over_linked(session: Session) -> list[dict]:
    """Every link to a project OTHER than a memory's declared ``project:<name>``
    home, with no independent topical tag overlap. Read-only.
    """
    findings: list[dict] = []
    rows = session.query(ProjectMemory).all()
    if not rows:
        return findings

    project_ids = {r.project_id for r in rows}
    memory_ids = {r.memory_id for r in rows}
    projects = {
        p.id: p
        for p in session.query(Project).filter(Project.id.in_(project_ids)).all()
    }
    memories = {
        m.id: m
        for m in session.query(Memory).filter(Memory.id.in_(memory_ids)).all()
    }
    proj_tag_cache: dict[str, set[str]] = {}

    for link in rows:
        proj = projects.get(link.project_id)
        mem = memories.get(link.memory_id)
        if proj is None or mem is None:
            continue
        home_name = _provenance_home_project_name(mem.tags)
        if not home_name:
            continue  # this memory makes no provenance claim — not our concern
        if (proj.name or "").strip() == home_name:
            continue  # this IS the declared home
        proj_tags = proj_tag_cache.get(proj.id)
        if proj_tags is None:
            proj_tags = _get_expanded_tags(proj)
            proj_tag_cache[proj.id] = proj_tags
        if topical_tags(mem.tags) & proj_tags:
            continue  # genuinely relevant elsewhere too — keep
        findings.append({
            "project_id": proj.id,
            "project_name": proj.name,
            "memory_id": mem.id,
            "memory_title": mem.title,
            "old_relevance_score": link.relevance_score,
            "declared_home": home_name,
            "reason": "decompose_copy_overlink",
        })
    return findings


def audit_project_link_spam(session: Session) -> list[dict]:
    """Union of :func:`audit_propagated_links` and
    :func:`audit_provenance_over_linked`, deduplicated on ``(project_id,
    memory_id)`` — the full picture :func:`repair_propagated_links` acts on.
    """
    seen: set[tuple[str, str]] = set()
    findings: list[dict] = []
    for f in audit_propagated_links(session) + audit_provenance_over_linked(session):
        key = (f["project_id"], f["memory_id"])
        if key in seen:
            continue
        seen.add(key)
        findings.append(f)
    return findings


def repair_propagated_links(
    session: Session, *, dry_run: bool = True, commit: bool = True
) -> dict:
    """Remove spurious project links: bookkeeping-tag propagation collisions
    (:func:`audit_propagated_links`) and decompose's over-broad copy of an
    already-spurious parent link (:func:`audit_provenance_over_linked`).

    Dry-run by default (report only, no writes) — flip with ``dry_run=False``.
    Returns ``{"found": N, "removed": N, "dry_run": bool, "links": [...]}``.
    """
    findings = audit_project_link_spam(session)
    stats = {
        "found": len(findings),
        "removed": 0,
        "dry_run": dry_run,
        "links": findings,
    }
    if dry_run or not findings:
        return stats

    for f in findings:
        session.query(ProjectMemory).filter(
            ProjectMemory.project_id == f["project_id"],
            ProjectMemory.memory_id == f["memory_id"],
        ).delete(synchronize_session=False)
        stats["removed"] += 1

    if commit:
        session.commit()
    else:
        session.flush()
    return stats
