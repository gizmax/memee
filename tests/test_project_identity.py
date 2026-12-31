"""Project identity: names are not paths, subdirs collapse, scratch is not a
project, and duplicates can be merged (audit 2026-11-14, plan item 3)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

import memee.engine.behavioral as behavioral
import memee.mcp_server as ms
from memee.storage.models import (
    AuditEvent,
    BehavioralEvidence,
    ContextBlob,
    Memory,
    MemoryValidation,
    Project,
    ProjectMemory,
    ProjectTag,
)
from memee.storage.projects import (
    ProjectLookupError,
    find_project,
    is_scratch_path,
    lookup_for_merge,
    merge_projects,
    resolve_project,
)


@pytest.fixture
def no_tmp_scratch(monkeypatch):
    """pytest's tmp_path is under the temp dir; treat it as a real place."""
    monkeypatch.setattr(behavioral, "_SCRATCH_ROOTS", ("/nonexistent-scratch",))


@pytest.fixture
def repo(tmp_path, no_tmp_scratch):
    root = tmp_path / "projects" / "TILEDUO"
    (root / ".git").mkdir(parents=True)
    (root / "app" / "src").mkdir(parents=True)
    return root


def _project(session, org, name, path, **kw):
    p = Project(organization_id=org.id, name=name, path=path,
                tags=kw.get("tags", []), stack=kw.get("stack", []))
    session.add(p)
    session.flush()
    return p


def _memory(session, title):
    m = Memory(type="pattern", title=title, content=title + " — content body",
               tags=["x"])
    session.add(m)
    session.flush()
    return m


def _link(session, proj, mem):
    session.add(ProjectMemory(project_id=proj.id, memory_id=mem.id))
    session.flush()


# ── _ensure_project / resolve_project ──────────────────────────────────────


def test_name_from_http_cwd_root_returns_existing_project(
    session, org, repo, monkeypatch
):
    real = _project(session, org, "TILEDUO", str(repo))
    monkeypatch.setattr(os, "getcwd", lambda: "/")
    monkeypatch.chdir("/")
    monkeypatch.setattr(ms, "_TRANSPORT", "http")
    before = session.query(Project).count()

    got = ms._ensure_project(session, "TILEDUO")

    assert got is not None and got.id == real.id
    assert session.query(Project).count() == before
    assert session.query(Project).filter_by(path="/TILEDUO").count() == 0


def test_name_lookup_is_case_insensitive_and_prefers_real_dir(
    session, org, repo
):
    _project(session, org, "TILEDUO", "/TILEDUO")  # phantom, not on disk
    real = _project(session, org, "TILEDUO", str(repo))
    assert resolve_project(session, "tileduo", allow_relative=False).id == real.id


def test_unknown_name_over_http_registers_nothing(session, org, monkeypatch):
    monkeypatch.chdir("/")
    before = session.query(Project).count()
    assert resolve_project(session, "NoSuchProject", allow_relative=False) is None
    assert resolve_project(session, "sub/dir", allow_relative=False) is None
    assert session.query(Project).count() == before


def test_unknown_name_on_stdio_without_dir_registers_nothing(
    session, org, tmp_path, monkeypatch, no_tmp_scratch
):
    monkeypatch.chdir(tmp_path)
    assert resolve_project(session, "NoSuchProject", allow_relative=True) is None
    assert session.query(Project).count() == 0


def test_subdirectory_collapses_to_repo_root(session, org, repo):
    real = _project(session, org, "TILEDUO", str(repo))
    got = resolve_project(session, str(repo / "app" / "src"))
    assert got.id == real.id
    assert session.query(Project).count() == 1


def test_unregistered_subdirectory_registers_the_root(session, org, repo):
    got = resolve_project(session, str(repo / "app" / "src"))
    assert got.path == str(repo.resolve())
    assert got.name == "TILEDUO"


def test_registered_subdirectory_keeps_its_own_row(session, org, repo):
    _project(session, org, "TILEDUO", str(repo))
    sub = _project(session, org, "app", str((repo / "app").resolve()))
    assert resolve_project(session, str(repo / "app")).id == sub.id


def test_relative_path_on_stdio_resolves_against_cwd(
    session, org, repo, monkeypatch
):
    monkeypatch.chdir(repo / "app")
    got = resolve_project(session, "src", allow_relative=True)
    assert got.path == str(repo.resolve())


def test_scratch_roots_are_never_registered(session, org, tmp_path):
    # Real scratch roots: tmp_path itself lives in the temp dir.
    d = tmp_path / "work"
    d.mkdir()
    assert is_scratch_path(str(d.resolve()))
    assert resolve_project(session, str(d)) is None
    ws = tmp_path / "Claude" / "scratch-workspaces" / "abc" / "scratch-2026-x"
    assert is_scratch_path(str(ws))
    assert session.query(Project).count() == 0


def test_claude_scratch_workspace_not_registered(session, org, no_tmp_scratch,
                                                 tmp_path):
    ws = tmp_path / "Library" / "Claude" / "scratch-workspaces" / "s1"
    ws.mkdir(parents=True)
    assert resolve_project(session, str(ws)) is None
    assert session.query(Project).count() == 0


def test_root_and_home_are_not_projects(session, org):
    assert resolve_project(session, "/") is None
    assert resolve_project(session, "~") is None


def test_mcp_record_with_name_links_existing_project(
    session, org, repo, monkeypatch
):
    real_id = _project(session, org, "TILEDUO", str(repo)).id
    session.commit()
    monkeypatch.setattr(ms, "_get_session", lambda: session)
    monkeypatch.setattr(ms, "_TRANSPORT", "http")
    monkeypatch.setattr(ms, "_request_session", lambda: None)
    monkeypatch.chdir("/")
    out = json.loads(asyncio.run(ms.memory_record(
        type="pattern",
        title="Hinge sampling must debounce panel swaps",
        content="Two writers dropped a swap; debounce in one place. Use when "
                "touching the hinge listener.",
        tags="kotlin,android",
        project_path="TILEDUO",
    )))
    assert out["status"] == "recorded", out
    links = session.query(ProjectMemory).all()
    assert [pm.project_id for pm in links] == [real_id]
    assert session.query(Project).count() == 1


def test_find_project_never_registers(session, org, repo):
    assert find_project(session, str(repo)) is None
    assert session.query(Project).count() == 0


# ── merge ──────────────────────────────────────────────────────────────────


def _merge_fixture(session, org, repo):
    phantom = _project(session, org, "TILEDUO", "/TILEDUO", tags=["kotlin"])
    real = _project(session, org, "TILEDUO", str(repo), tags=["android"])
    session.add(ProjectTag(project_id=phantom.id, tag="kotlin"))
    shared = _memory(session, "Shared memory linked to both rows")
    only_phantom = _memory(session, "Memory only on the phantom row")
    only_real = _memory(session, "Memory only on the real row")
    _link(session, phantom, shared)
    _link(session, real, shared)
    _link(session, phantom, only_phantom)
    _link(session, real, only_real)
    shared.validated_project_ids = [phantom.id, real.id]
    shared.same_project_val_counts = {phantom.id: 2, real.id: 1}
    shared.project_count = 2
    only_phantom.validated_project_ids = [phantom.id]
    only_phantom.same_project_val_counts = {phantom.id: 1}
    only_phantom.project_count = 1
    session.add(MemoryValidation(memory_id=only_phantom.id,
                                 project_id=phantom.id, validated=True))
    session.add(BehavioralEvidence(memory_id=shared.id, project_key=phantom.id,
                                   day="2026-11-14", polarity="support", source="test",
                                   weight=0.2))
    session.add(ContextBlob(title="TILEDUO: handoff", content="next steps",
                            project="/TILEDUO"))
    session.commit()
    return phantom, real, shared, only_phantom, only_real


def _snapshot(session):
    return (
        sorted((pm.project_id, pm.memory_id)
               for pm in session.query(ProjectMemory).all()),
        session.query(Project).count(),
        session.query(AuditEvent).count(),
        sorted((v.project_id or "") for v in session.query(MemoryValidation)),
    )


def test_merge_dry_run_writes_nothing(session, org, repo):
    phantom, real, *_ = _merge_fixture(session, org, repo)
    before = _snapshot(session)
    rep = merge_projects(session, phantom, real, apply=False)
    session.commit()
    assert _snapshot(session) == before
    assert rep.links_moved == 1 and rep.links_duplicate == 1
    assert rep.validations_repointed == 1
    assert rep.behavioral_rewritten == 1
    assert rep.path_rewrites == {"context_blobs": 1}
    assert rep.breadth_rewritten == 2 and rep.breadth_collapsed == 1


def test_merge_moves_links_without_duplicates(session, org, repo):
    phantom, real, shared, only_phantom, only_real = _merge_fixture(
        session, org, repo)
    pid, rid = phantom.id, real.id
    merge_projects(session, phantom, real, apply=True)
    session.commit()

    assert session.get(Project, pid) is None
    links = sorted(pm.memory_id for pm in
                   session.query(ProjectMemory).filter_by(project_id=rid))
    assert links == sorted([shared.id, only_phantom.id, only_real.id])
    assert session.query(ProjectMemory).count() == 3
    assert session.query(MemoryValidation).one().project_id == rid
    assert set(real.tags) == {"android", "kotlin"}
    assert [t.tag for t in session.query(ProjectTag).filter_by(project_id=rid)] \
        == ["kotlin"]
    session.refresh(shared)
    assert shared.validated_project_ids == [rid]
    assert shared.same_project_val_counts == {rid: 3}
    assert shared.project_count == 1
    session.refresh(only_phantom)
    assert only_phantom.validated_project_ids == [rid]
    assert only_phantom.project_count == 1
    assert session.query(BehavioralEvidence).one().project_key == rid
    assert session.query(ContextBlob).one().project == str(repo)
    audits = session.query(AuditEvent).filter_by(action="project_merge").all()
    assert sorted(a.memory_id for a in audits) == sorted(
        [shared.id, only_phantom.id])


def test_merge_into_itself_refused(session, org, repo):
    p = _project(session, org, "TILEDUO", str(repo))
    with pytest.raises(ProjectLookupError):
        merge_projects(session, p, p, apply=True)


def test_lookup_for_merge_rejects_ambiguous_name(session, org, repo):
    phantom = _project(session, org, "TILEDUO", "/TILEDUO")
    _project(session, org, "TILEDUO", str(repo))
    with pytest.raises(ProjectLookupError, match="ambiguous"):
        lookup_for_merge(session, "TILEDUO")
    assert lookup_for_merge(session, "/TILEDUO").id == phantom.id
    assert lookup_for_merge(session, phantom.id[:8]).id == phantom.id


def test_cli_merge_dry_run_then_apply(session, org, repo):
    from memee import config
    from memee.cli import cli

    phantom, real, *_ = _merge_fixture(session, org, repo)
    pid = phantom.id
    config.settings = config.Settings(db_path=os.environ["MEMEE_DB_PATH"])
    runner = CliRunner()

    res = runner.invoke(cli, ["project", "merge", "/TILEDUO", str(repo)])
    assert res.exit_code == 0, res.output
    assert "DRY RUN" in res.output and "--apply" in res.output
    session.expire_all()
    assert session.get(Project, pid) is not None

    res = runner.invoke(cli, ["project", "merge", "/TILEDUO", str(repo),
                              "--apply", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["applied"] is True and data["links_moved"] == 1
    session.expire_all()
    assert session.get(Project, pid) is None
    assert session.query(ProjectMemory).filter_by(project_id=real.id).count() == 3


def test_cli_merge_ambiguous_exits_2(session, org, repo):
    from memee import config
    from memee.cli import cli

    _merge_fixture(session, org, repo)
    config.settings = config.Settings(db_path=os.environ["MEMEE_DB_PATH"])
    res = CliRunner().invoke(cli, ["project", "merge", "TILEDUO", str(repo)])
    assert res.exit_code == 2
    assert "ambiguous" in res.output


def test_path_is_kept_as_given_for_abs(session, org, repo):
    assert Path(resolve_project(session, str(repo)).path) == repo.resolve()
