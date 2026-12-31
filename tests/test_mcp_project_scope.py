"""MCP writes default to the caller's project (2026-09-10).

Measured on the real brain: one stdio client wrote 190 memories and 199
episodes from a game project without ever passing ``project_path``. None got
a ``ProjectMemory`` link, so all of them were eligible for every other
project's briefing, and its ``context_write`` blobs (no project = global)
opened every briefing on every project.

``_default_project_path`` now resolves a project for a write that names
none — client roots → ``MEMEE_PROJECT`` → cwd (stdio only) — and registers /
links it the way ``memee project register`` + ``memee record --project`` do.
Home and ``/`` are "unknown", never a project.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import memee.mcp_server as ms
from memee.storage.models import ContextBlob, Memory, Project, ProjectMemory


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def wired(monkeypatch, session):
    """Point the MCP tools at the test session; neutral transport + env."""
    monkeypatch.setattr(ms, "_get_session", lambda: session)
    monkeypatch.setattr(ms, "_TRANSPORT", "stdio")
    monkeypatch.setattr(ms, "_request_session", lambda: None)
    # pytest's tmp_path lives under the temp dir, which project identity
    # treats as scratch (never a project). These tests are about scope
    # resolution, so take the temp dir off the scratch list for them.
    import memee.engine.behavioral as behavioral

    monkeypatch.setattr(behavioral, "_SCRATCH_ROOTS", ("/nonexistent-scratch",))
    monkeypatch.delenv(ms.PROJECT_ENV, raising=False)
    monkeypatch.delenv(ms.TRANSPORT_ENV, raising=False)
    ms._roots_cache.clear()
    return session


@pytest.fixture
def proj_dir(tmp_path):
    d = tmp_path / "proj-a"
    d.mkdir()
    return d


def _cwd(monkeypatch, path: Path):
    monkeypatch.setattr(os, "getcwd", lambda: str(path))


def _record(title="Pool DB connections in the worker", **kw):
    return json.loads(_run(ms.memory_record(
        type="pattern",
        title=title,
        content=(
            "Open one pool per process and reuse it; a connection per request "
            "exhausted Postgres under load. Use when a worker talks to the DB."
        ),
        tags="python,database",
        **kw,
    )))


def _links(session, memory_id):
    return [
        session.get(Project, pm.project_id).path
        for pm in session.query(ProjectMemory).filter_by(memory_id=memory_id).all()
    ]


# ── resolution order ───────────────────────────────────────────────────────


def test_stdio_write_without_project_links_to_cwd_project(wired, monkeypatch, proj_dir):
    _cwd(monkeypatch, proj_dir)
    out = _record()
    assert out["status"] == "recorded", out
    mid = out["memory"]["id"]
    assert _links(wired, mid) == [str(proj_dir.resolve())]
    # Registered like ``memee project register``: basename as the name.
    proj = wired.query(Project).filter_by(path=str(proj_dir.resolve())).one()
    assert proj.name == "proj-a"


def test_http_write_without_project_is_not_linked(wired, monkeypatch, proj_dir):
    monkeypatch.setattr(ms, "_TRANSPORT", "http")
    _cwd(monkeypatch, proj_dir)
    out = _record()
    assert out["status"] == "recorded", out
    assert _links(wired, out["memory"]["id"]) == []
    assert wired.query(Project).count() == 0


def test_env_project_wins_over_cwd(wired, monkeypatch, proj_dir, tmp_path):
    env_dir = tmp_path / "env-proj"
    env_dir.mkdir()
    monkeypatch.setenv(ms.PROJECT_ENV, str(env_dir))
    _cwd(monkeypatch, proj_dir)
    out = _record()
    assert _links(wired, out["memory"]["id"]) == [str(env_dir.resolve())]


def test_client_roots_win_over_env_and_cwd(wired, monkeypatch, proj_dir, tmp_path):
    env_dir = tmp_path / "env-proj"
    env_dir.mkdir()
    root_dir = tmp_path / "root-proj"
    root_dir.mkdir()
    monkeypatch.setenv(ms.PROJECT_ENV, str(env_dir))
    _cwd(monkeypatch, proj_dir)

    class FakeSession:
        async def list_roots(self):
            return SimpleNamespace(roots=[
                SimpleNamespace(uri="https://example.com/not-a-file"),
                SimpleNamespace(uri=root_dir.resolve().as_uri()),
            ])

    monkeypatch.setattr(ms, "_request_session", lambda: FakeSession())
    out = _record()
    assert _links(wired, out["memory"]["id"]) == [str(root_dir.resolve())]


def test_roots_failure_falls_through_to_env(wired, monkeypatch, proj_dir, tmp_path):
    env_dir = tmp_path / "env-proj"
    env_dir.mkdir()
    monkeypatch.setenv(ms.PROJECT_ENV, str(env_dir))

    class Unsupported:
        async def list_roots(self):
            raise RuntimeError("Method not found")

    monkeypatch.setattr(ms, "_request_session", lambda: Unsupported())
    out = _record()
    assert _links(wired, out["memory"]["id"]) == [str(env_dir.resolve())]


def test_home_directory_is_not_a_project(wired, monkeypatch):
    # conftest isolates $HOME to a tmp dir; a stdio server started in ~ must
    # not file everything under one giant "home" project.
    _cwd(monkeypatch, Path.home())
    out = _record()
    assert out["status"] == "recorded", out
    assert _links(wired, out["memory"]["id"]) == []
    assert wired.query(Project).count() == 0


def test_filesystem_root_is_not_a_project(wired, monkeypatch):
    _cwd(monkeypatch, Path("/"))
    out = _record()
    assert _links(wired, out["memory"]["id"]) == []


def test_explicit_project_path_still_wins(wired, monkeypatch, proj_dir, tmp_path):
    other = tmp_path / "explicit"
    other.mkdir()
    _cwd(monkeypatch, proj_dir)
    out = _record(project_path=str(other))
    assert _links(wired, out["memory"]["id"]) == [str(other.resolve())]


def test_decision_and_antipattern_records_link_too(wired, monkeypatch, proj_dir):
    _cwd(monkeypatch, proj_dir)
    dec = json.loads(_run(ms.decision_record(
        chosen="SQLAlchemy 2.0 ORM",
        title="ORM choice for the worker service",
        alternatives=json.dumps([{"name": "raw sqlite3", "reason_rejected": "no migrations"}]),
    )))
    assert dec["status"] == "recorded", dec
    ap = json.loads(_run(ms.antipattern_record(
        title="Never block the event loop with sync DB calls",
        trigger="Calling a sync DB driver inside an async handler",
        consequence="Every request stalls behind the slowest query",
        severity="medium",
        tags="python,async",
    )))
    assert ap["status"] == "recorded", ap
    expected = [str(proj_dir.resolve())]
    assert _links(wired, dec["decision"]["memory_id"]) == expected
    assert _links(wired, ap["anti_pattern"]["memory_id"]) == expected


def test_transport_detection_reads_the_request_context(monkeypatch):
    monkeypatch.setattr(ms, "_TRANSPORT", None)
    monkeypatch.delenv(ms.TRANSPORT_ENV, raising=False)

    class Srv:
        request_context = SimpleNamespace(request=object())

    monkeypatch.setattr(ms.mcp, "_mcp_server", Srv())
    assert ms._current_transport() == "http"
    Srv.request_context = SimpleNamespace(request=None)
    assert ms._current_transport() == "stdio"

    class NoCtx:
        @property
        def request_context(self):
            raise LookupError("outside a request")

    monkeypatch.setattr(ms.mcp, "_mcp_server", NoCtx())
    assert ms._current_transport() == "stdio"
    monkeypatch.setenv(ms.TRANSPORT_ENV, "http")
    assert ms._current_transport() == "http"


# ── context blobs ──────────────────────────────────────────────────────────


def _contexts_resource():
    chunks = _run(ms.mcp.read_resource("memee://contexts"))
    return "".join(getattr(c, "content", "") for c in chunks)


def test_context_blob_defaults_to_the_stdio_project_and_stays_there(
    wired, monkeypatch, proj_dir, tmp_path,
):
    from memee.engine.router import smart_briefing

    _cwd(monkeypatch, proj_dir)
    out = json.loads(_run(ms.context_write(
        title="Harbor rear transition blocked by ridge overlap",
        content="Mesh overlap at chunk seam; next: re-bake the ridge collider.",
    )))
    assert out["status"] == "written", out
    blob = wired.get(ContextBlob, out["context"]["id"])
    assert blob.project == str(proj_dir.resolve())

    other = tmp_path / "proj-b"
    other.mkdir()
    # Project B's briefing (Layer 0.6) must not open with A's handoff …
    assert "Harbor rear transition" not in smart_briefing(
        wired, str(other), task="add a REST endpoint"
    )
    # … while A's does.
    assert "Harbor rear transition" in smart_briefing(
        wired, str(proj_dir), task="add a REST endpoint"
    )
    # ``memee://contexts`` follows the same rule, served for B vs A.
    _cwd(monkeypatch, other)
    assert "Harbor rear transition" not in _contexts_resource()
    _cwd(monkeypatch, proj_dir)
    assert "Harbor rear transition" in _contexts_resource()


def test_context_blob_with_no_resolvable_project_is_global(
    wired, monkeypatch, proj_dir, tmp_path,
):
    from memee.engine.router import smart_briefing

    # HTTP, no roots, no env: nothing to scope to → global, by design.
    monkeypatch.setattr(ms, "_TRANSPORT", "http")
    out = json.loads(_run(ms.context_write(
        title="Global handoff visible everywhere",
        content="No project known; this one shows in every briefing.",
    )))
    blob = wired.get(ContextBlob, out["context"]["id"])
    assert blob.project in (None, "")
    for p in (proj_dir, tmp_path / "proj-b"):
        assert "Global handoff visible everywhere" in smart_briefing(
            wired, str(p), task="anything"
        )


def test_get_briefing_scopes_layer06_to_the_default_project(
    wired, monkeypatch, proj_dir, tmp_path,
):
    from memee.engine.context_store import write_context

    other = tmp_path / "proj-b"
    other.mkdir()
    write_context(wired, "B-only handoff pending", "body", project=str(other))
    write_context(wired, "A-only handoff pending", "body", project=str(proj_dir))
    _cwd(monkeypatch, proj_dir)
    text = _run(ms.get_briefing(task="continue"))
    assert "A-only handoff pending" in text
    assert "B-only handoff pending" not in text


# ── adoption visibility ────────────────────────────────────────────────────


def test_adoption_shows_a_projects_column(wired, monkeypatch, proj_dir):
    from click.testing import CliRunner

    from memee import config
    from memee.cli import cli

    _cwd(monkeypatch, proj_dir)
    out = _record()
    assert out["status"] == "recorded", out
    wired.commit()

    config.settings = config.Settings(db_path=os.environ["MEMEE_DB_PATH"])
    res = CliRunner().invoke(cli, ["adoption", "--since", "7d"])
    assert res.exit_code == 0, res.output
    header = next(ln for ln in res.output.splitlines() if "records" in ln)
    assert header.rstrip().endswith("projects")
    rows = [ln for ln in res.output.splitlines()
            if re.search(r"\s1\s+1\s*$", ln)]
    assert rows, res.output  # one record, linked to one project


def test_unlinked_records_show_zero_projects(wired, monkeypatch, proj_dir):
    from click.testing import CliRunner

    from memee import config
    from memee.cli import cli

    monkeypatch.setattr(ms, "_TRANSPORT", "http")
    out = _record()
    assert out["status"] == "recorded", out
    wired.commit()
    assert wired.query(Memory).count() == 1

    config.settings = config.Settings(db_path=os.environ["MEMEE_DB_PATH"])
    res = CliRunner().invoke(cli, ["adoption", "--since", "7d"])
    assert res.exit_code == 0, res.output
    rows = [ln for ln in res.output.splitlines()
            if re.search(r"\s1\s+0\s*$", ln)]
    assert rows, res.output  # one record, zero projects — the Codex signature
