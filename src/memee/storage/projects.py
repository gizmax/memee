"""Project identity — which ``Project`` row a caller-supplied value means.

Every write path used to do ``Path(value).expanduser().resolve()`` and look
the result up by exact path. Three things went wrong with that in the live
DB (audit 2026-11-14):

1. **A name is not a path.** The HTTP server runs with cwd ``/``, so a client
   that sent ``project_path="TILEDUO"`` registered a phantom project
   ``/TILEDUO`` next to the real ``~/projects/TILEDUO``. The router's
   stay-home rule then treated the project's own memories as foreign.
2. **A subdirectory is not another project.** ``…/repo/src`` minted its own
   row instead of resolving to the repository root.
3. **Scratch space is not a project.** Temp dirs and the Claude desktop
   ``scratch-workspaces`` were registered as projects.

:func:`find_project` (read-only) and :func:`resolve_project` (register when
missing) are the one place that answers the question now. Path collapsing
and the temp-dir test reuse ``engine.behavioral`` (``project_key``,
``_is_scratch``) so "same project" means the same thing for behavioural
evidence and for project links.

:func:`merge_projects` folds a duplicate row into the canonical one —
``memee project merge`` (dry run by default).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.orm import Session

from memee.storage.models import Project

# Path components that mark throwaway workspaces outside the temp dirs that
# ``behavioral._is_scratch`` already knows (Claude desktop keeps per-chat
# scratch dirs under ~/Library/Application Support/Claude/scratch-workspaces).
_SCRATCH_COMPONENTS = frozenset({"scratch-workspaces"})

# Audit verb for one memory link moved by ``merge_projects``. A plain string
# (``log_event`` accepts any verb) so this module needs no change in audit.py.
ACTION_PROJECT_MERGE = "project_merge"


def normalize_name(name: str | None) -> str:
    """Case- and whitespace-insensitive key for a project name."""
    return " ".join((name or "").split()).casefold()


def is_scratch_path(path: str) -> bool:
    """True for temp dirs and scratch workspaces — never a project."""
    from memee.engine.behavioral import _is_scratch

    if not path:
        return False
    if _is_scratch(path):
        return True
    return any(part in _SCRATCH_COMPONENTS for part in Path(path).parts)


def _is_root_or_home(path: str) -> bool:
    p = Path(path)
    if p == Path(p.anchor):
        return True
    try:
        return p == Path.home().resolve()
    except (OSError, RuntimeError):
        return False


def is_path_like(value: str) -> bool:
    """A value that names a location rather than a project label."""
    v = (value or "").strip()
    return (
        os.path.isabs(v)
        or v.startswith("~")
        or os.sep in v
        or (os.altsep is not None and os.altsep in v)
        or v in (".", "..")
    )


def _link_count(session: Session, project: Project) -> int:
    from memee.storage.models import ProjectMemory

    return session.query(ProjectMemory).filter_by(project_id=project.id).count()


def _rank_same_name(session: Session, project: Project) -> tuple:
    """Sort key among same-name rows: a path that exists on disk first (the
    phantom ``/NAME`` rows do not), then the most linked memories."""
    path = project.path or ""
    exists = bool(path) and os.path.isdir(path)
    return (exists, _link_count(session, project))


def find_by_name(session: Session, name: str) -> Project | None:
    """The best existing project called ``name`` (normalized), or None."""
    key = normalize_name(name)
    if not key:
        return None
    candidates = [
        p for p in session.query(Project).all() if normalize_name(p.name) == key
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: _rank_same_name(session, p))


def repo_key(path: str | None) -> str:
    """The same for every checkout of one repository, ``""`` when it has no
    remote. Two projects called "web" are told apart by it. It is a hash, so the
    address itself goes nowhere."""
    import configparser
    import hashlib

    if not path:
        return ""
    config = configparser.RawConfigParser(strict=False, allow_no_value=True)
    try:
        config.read(Path(worktree_main(path)) / ".git" / "config", encoding="utf-8")
        url = config.get('remote "origin"', "url")
    except (configparser.Error, OSError, ValueError):
        return ""
    found = re.match(r"(?:\w[\w+.-]*://)?(?:[^@/]*@)?([\w.-]+)(?::\d+(?=/))?[:/]+(.+)", url or "")
    if url is None or not found or url.startswith(("/", ".", "~", "file:")):
        return ""  # a folder on this disk says nothing to others
    where = f"{found[1]}/{found[2].strip('/').removesuffix('.git')}".lower()
    return hashlib.sha256(where.encode()).hexdigest()[:16]


def _by_alias(session: Session, alias: str) -> Project | None:
    from memee.storage.models import ProjectAlias

    row = session.get(ProjectAlias, alias[:512]) if alias else None
    return session.get(Project, row.project_id) if row is not None else None


def project_at(session: Session, path: str) -> Project | None:
    """The project registered at exactly this path, one merged away from it,
    or the main checkout's when the path is a linked git worktree."""
    if not path:
        return None
    proj = session.query(Project).filter_by(path=path).first() or _by_alias(session, path)
    if proj is None:
        main = worktree_main(path)
        if main != path:
            proj = session.query(Project).filter_by(path=main).first() or _by_alias(
                session, main)
    return proj


def worktree_main(path: str) -> str:
    """The main checkout of a linked git worktree, else ``path``.

    A release or agent worktree (``Game-0.4.9`` beside ``Game``) is the same
    project; its ``.git`` is a file pointing into the main repository."""
    try:
        text = (Path(path) / ".git").read_text(encoding="utf-8", errors="replace")
    except OSError:  # a directory (the main checkout), or no repository
        return path
    head, sep, _ = text.partition("gitdir:")[2].strip().partition("/.git/worktrees/")
    return head if sep and os.path.isabs(head) and os.path.isdir(head) else path


def canonical_path(session: Session, value: str) -> str:
    """Absolute, repo-root-collapsed path for a path-like ``value``.

    ``""`` when the value is not a usable project location: empty, scratch,
    the filesystem root or home. A registered subdirectory keeps its own
    path (``behavioral.project_key`` checks the exact path before the root).
    """
    from memee.engine.behavioral import project_key

    raw = (value or "").strip()
    if not raw:
        return ""
    try:
        resolved = str(Path(raw).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return ""
    if is_scratch_path(resolved) or _is_root_or_home(resolved):
        return ""
    key = project_key(session, resolved)
    if not key:
        return ""
    if not key.startswith(os.sep) and not os.path.isabs(key):
        # project_key answered with a registered Project id.
        proj = session.get(Project, key)
        return (proj.path or "") if proj is not None else ""
    if is_scratch_path(key) or _is_root_or_home(key):
        return ""
    return worktree_main(key)


def find_project(
    session: Session, value: str, *, allow_relative: bool = True
) -> Project | None:
    """The existing ``Project`` that ``value`` means, without registering.

    - absolute or ``~`` path → resolved, collapsed to the repository root
      (an exact registered subdirectory wins), looked up by path;
    - bare name (no separator) → an existing project of that name;
      on stdio a bare name that is a real subdirectory of cwd also counts;
    - other relative paths → resolved against cwd only when
      ``allow_relative`` (stdio: cwd is the client's project). Over HTTP the
      server's cwd means nothing, so they never resolve.
    """
    raw = (value or "").strip()
    if not raw:
        return None
    absolute = os.path.isabs(raw) or raw.startswith("~")
    if not absolute and not is_path_like(raw):
        proj = find_by_name(session, raw) or _by_alias(session, normalize_name(raw))
        if proj is not None:
            return proj
        # An unknown name is no path: resolved against cwd it would collapse
        # to the repository there and file the memory under that project.
        if allow_relative and not Path(raw).is_dir():
            return None
    if not absolute and not allow_relative:
        return None
    path = canonical_path(session, raw)
    if not path:
        return None
    return project_at(session, path)


def resolve_project(
    session: Session, value: str, *, allow_relative: bool = True
) -> Project | None:
    """:func:`find_project`, registering the project when it is missing.

    Registers only a real location: an absolute/``~`` path, or (with
    ``allow_relative``) a relative path that exists as a directory. A bare
    name that matches no project is never turned into ``cwd/name``.
    """
    proj = find_project(session, value, allow_relative=allow_relative)
    if proj is not None:
        return proj
    raw = (value or "").strip()
    if not raw:
        return None
    absolute = os.path.isabs(raw) or raw.startswith("~")
    if not absolute:
        if not allow_relative:
            return None
        try:
            if not Path(raw).expanduser().resolve().is_dir():
                return None
        except (OSError, RuntimeError, ValueError):
            return None
    path = canonical_path(session, raw)
    if not path:
        return None
    from memee.engine.import_history import _ensure_organization

    org = _ensure_organization(session)
    proj = Project(
        organization_id=org.id,
        name=Path(path).name or path,
        path=path,
        tags=[],
        stack=[],
    )
    session.add(proj)
    session.flush()
    return proj


# ── Merge ──────────────────────────────────────────────────────────────────


@dataclass
class MergeReport:
    """What :func:`merge_projects` did — or, in a dry run, would do."""

    source_id: str
    target_id: str
    links_moved: int = 0
    links_duplicate: int = 0
    validations_repointed: int = 0
    tags_added: list[str] = field(default_factory=list)
    breadth_rewritten: int = 0
    breadth_collapsed: int = 0
    behavioral_rewritten: int = 0
    path_rewrites: dict[str, int] = field(default_factory=dict)
    applied: bool = False

    def as_dict(self) -> dict:
        return {
            "source_id": self.source_id,
            "target_id": self.target_id,
            "links_moved": self.links_moved,
            "links_duplicate": self.links_duplicate,
            "validations_repointed": self.validations_repointed,
            "tags_added": list(self.tags_added),
            "breadth_rewritten": self.breadth_rewritten,
            "breadth_collapsed": self.breadth_collapsed,
            "behavioral_rewritten": self.behavioral_rewritten,
            "path_rewrites": dict(self.path_rewrites),
            "applied": self.applied,
        }


class ProjectLookupError(ValueError):
    """A merge argument matched no project, or more than one."""


def lookup_for_merge(session: Session, ref: str) -> Project:
    """Exactly one project for a CLI argument: id, id prefix (≥ 6 chars),
    path (``~`` expanded, exact as stored), or a *unique* name."""
    ref = (ref or "").strip()
    if not ref:
        raise ProjectLookupError("empty project reference")
    proj = session.get(Project, ref)
    if proj is not None:
        return proj
    projects = session.query(Project).all()
    if is_path_like(ref):
        want = {ref, os.path.expanduser(ref)}
        hits = [p for p in projects if (p.path or "") in want]
        if not hits:
            try:
                resolved = str(Path(ref).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                resolved = ""
            hits = [p for p in projects if resolved and p.path == resolved]
    else:
        hits = []
        if len(ref) >= 6:
            hits = [p for p in projects if p.id.startswith(ref)]
        if not hits:
            key = normalize_name(ref)
            hits = [p for p in projects if normalize_name(p.name) == key]
    if not hits:
        raise ProjectLookupError(f"no project matches {ref!r}")
    if len(hits) > 1:
        listing = "; ".join(f"{p.id[:8]} {p.name} {p.path or '-'}" for p in hits)
        raise ProjectLookupError(
            f"{ref!r} is ambiguous ({len(hits)} projects: {listing}) — "
            "pass an id or a path"
        )
    return hits[0]


def merge_projects(
    session: Session, source: Project, target: Project, *, apply: bool = False
) -> MergeReport:
    """Fold ``source`` into ``target``.

    Moves every ``project_memories`` link (a memory already linked to the
    target keeps the target's row; the source's copy is dropped), repoints
    ``memory_validations``, unions tags/stack, rewrites the source id in each
    memory's validation-breadth fields (``validated_project_ids``,
    ``same_project_val_counts``, ``project_count`` when the two collapse into
    one) and in ``behavioral_evidence.project_key``, and rewrites the
    source's path in the path-keyed tables (sessions, context blobs, the
    session-learn queue, episodes). Then deletes the source row.

    ``apply=False`` (the default) only counts; nothing is written. With
    ``apply=True`` changes are added to ``session`` with one
    ``project_merge`` audit row per moved/dropped link — the caller commits.
    """
    from memee.storage.audit import log_event
    from memee.storage.models import (
        AgentSession,
        BehavioralEvidence,
        ContextBlob,
        Episode,
        Memory,
        MemoryValidation,
        ProjectMemory,
        ProjectTag,
        SessionLearnQueue,
    )

    if source.id == target.id:
        raise ProjectLookupError("cannot merge a project into itself")

    rep = MergeReport(source_id=source.id, target_id=target.id, applied=apply)
    sid, tid = source.id, target.id

    # 1. Memory links.
    target_mem_ids = {
        mid for (mid,) in session.query(ProjectMemory.memory_id)
        .filter_by(project_id=tid).all()
    }
    src_links = session.query(ProjectMemory).filter_by(project_id=sid).all()
    moved: list[tuple[str, str]] = []
    for link in src_links:
        if link.memory_id in target_mem_ids:
            rep.links_duplicate += 1
            moved.append((link.memory_id, "dup"))
        else:
            rep.links_moved += 1
            moved.append((link.memory_id, "move"))

    # 2. Validations.
    rep.validations_repointed = (
        session.query(MemoryValidation).filter_by(project_id=sid).count()
    )

    # 3. Tags / stack.
    new_tags = [t for t in (source.tags or []) if t not in (target.tags or [])]
    new_stack = [s for s in (source.stack or []) if s not in (target.stack or [])]
    rep.tags_added = new_tags + [s for s in new_stack if s not in new_tags]

    # 4. Breadth fields on memories.
    breadth_rows = []
    for mem in session.query(Memory).all():
        ids = list(mem.validated_project_ids or [])
        counts = dict(mem.same_project_val_counts or {})
        if sid not in ids and sid not in counts:
            continue
        breadth_rows.append(mem)
        rep.breadth_rewritten += 1
        if sid in ids and tid in ids:
            rep.breadth_collapsed += 1

    # 5. Behavioural evidence keys (id when registered, else the path).
    keys = [sid] + ([source.path] if source.path else [])
    rep.behavioral_rewritten = (
        session.query(BehavioralEvidence)
        .filter(BehavioralEvidence.project_key.in_(keys)).count()
    )

    # 6. Path-keyed tables.
    path_models = {
        "agent_sessions": AgentSession,
        "context_blobs": ContextBlob,
        "session_learn_queue": SessionLearnQueue,
        "episodes": Episode,
    }
    if source.path and target.path and source.path != target.path:
        for label, model in path_models.items():
            n = session.query(model).filter(model.project == source.path).count()
            if n:
                rep.path_rewrites[label] = n

    if not apply:
        return rep

    # ── apply ──
    for link in src_links:
        mem_id = link.memory_id
        if mem_id not in target_mem_ids:
            session.add(ProjectMemory(
                project_id=tid,
                memory_id=mem_id,
                relevance_score=link.relevance_score,
                applied=link.applied,
                applied_at=link.applied_at,
                outcome=link.outcome,
                outcome_notes=link.outcome_notes,
                outcome_evidence_type=link.outcome_evidence_type,
                outcome_evidence_ref=link.outcome_evidence_ref,
            ))
            target_mem_ids.add(mem_id)
        session.delete(link)
    for mem_id, _kind in moved:
        log_event(session, ACTION_PROJECT_MERGE, memory_id=mem_id,
                  actor_agent=os.environ.get("MEMEE_AGENT", "") or "cli")

    session.query(MemoryValidation).filter_by(project_id=sid).update(
        {MemoryValidation.project_id: tid}, synchronize_session=False
    )

    if new_tags:
        target.tags = list(target.tags or []) + new_tags
    if new_stack:
        target.stack = list(target.stack or []) + new_stack
    have = {t for (t,) in session.query(ProjectTag.tag).filter_by(project_id=tid)}
    for pt in session.query(ProjectTag).filter_by(project_id=sid).all():
        if pt.tag not in have:
            session.add(ProjectTag(project_id=tid, tag=pt.tag))
            have.add(pt.tag)
        session.delete(pt)
    if source.last_active and (
        target.last_active is None or source.last_active > target.last_active
    ):
        target.last_active = source.last_active
    if not target.description and source.description:
        target.description = source.description

    for mem in breadth_rows:
        ids = list(mem.validated_project_ids or [])
        if sid in ids:
            collapsed = tid in ids
            ids = [tid if i == sid else i for i in ids]
            ids = list(dict.fromkeys(ids))
            mem.validated_project_ids = ids
            if collapsed:
                mem.project_count = max(0, (mem.project_count or 0) - 1)
        counts = dict(mem.same_project_val_counts or {})
        if sid in counts:
            counts[tid] = counts.get(tid, 0) + counts.pop(sid)
            mem.same_project_val_counts = counts

    session.query(BehavioralEvidence).filter(
        BehavioralEvidence.project_key.in_(keys)
    ).update({BehavioralEvidence.project_key: tid}, synchronize_session=False)

    for label in rep.path_rewrites:
        model = path_models[label]
        session.query(model).filter(model.project == source.path).update(
            {model.project: target.path}, synchronize_session=False
        )

    from memee.storage.models import ProjectAlias

    session.query(ProjectAlias).filter_by(project_id=sid).update(
        {ProjectAlias.project_id: tid}, synchronize_session=False
    )
    aliases = {source.path or "", normalize_name(source.name)}
    aliases -= {"", target.path, normalize_name(target.name)}
    for alias in aliases:
        session.merge(ProjectAlias(alias=alias[:512], project_id=tid))

    session.flush()
    session.delete(source)
    session.flush()
    return rep


# ── Project families and cross-project merges ───────────────────────────────


def _ident(value: str | None) -> str:
    import re
    import unicodedata

    plain = unicodedata.normalize("NFKD", value or "")
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return re.sub(r"[\W_]+", "", plain.lower())


def same_family(a: str | None, b: str | None) -> bool:
    """Two project names that denote one product.

    ``SilentUboat`` and ``SilentUboat-0.4.9`` are two checkouts of one game:
    one normalised name is a prefix (4+ characters) of the other.
    """
    ka, kb = _ident(a), _ident(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    short, long_ = sorted((ka, kb), key=len)
    return len(short) >= 4 and long_.startswith(short)


def _linked_projects(memory) -> list[Project]:
    return [pm.project for pm in (memory.projects or []) if pm.project is not None]


def _is_general(memory) -> bool:
    from memee.engine.scope import SCOPE_CROSS, scope_label

    return scope_label(memory) == SCOPE_CROSS


def merge_crosses_projects(a, b) -> bool:
    """True when folding ``a`` into ``b`` would mix two projects' facts.

    Similar wording is not the same fact when one describes one product and
    the other another. Unlinked memories, checkouts of one product, and pairs
    both labelled general may merge.
    """
    pa, pb = _linked_projects(a), _linked_projects(b)
    if not pa or not pb or (_is_general(a) and _is_general(b)):
        return False
    return not any(
        x.id == y.id or same_family(x.name, y.name) for x in pa for y in pb
    )


def write_crosses_projects(session: Session, existing, value: str | None) -> bool:
    """:func:`merge_crosses_projects` for a memory not written yet, whose
    project is the caller-supplied path or name ``value``."""
    linked = _linked_projects(existing)
    if not linked or not (value or "").strip() or _is_general(existing):
        return False
    home = find_project(session, value)
    if home is None:
        return False
    return not any(p.id == home.id or same_family(p.name, home.name) for p in linked)
