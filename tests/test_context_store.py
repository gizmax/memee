"""v2.4.20 (plan 2.2) — the context store, and why it is not the memory store.

The quality gate rejects "todo", "tbd" and meeting notes on purpose:
that is not organizational knowledge. But it is exactly the shape of an
interrupted task's handoff, so handoffs get their own table with no
gate, no confidence, no maturity, no dedup.

Coverage:
  * ``write_context`` stores what ``run_quality_gate`` would reject, and
    the gate is genuinely not on the path;
  * a blob never becomes a Memory;
  * MCP ``context_write`` / ``context_read`` / ``context_list`` round-trip,
    including handle resolution and an unknown handle;
  * the briefing grows an "Open contexts" block of *pointers* — title,
    age, handle — that disappears once resolved;
  * ``memee context list|show|resolve`` on the CLI;
  * ``AgentSession`` is upserted per conversation, not per write.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from click.testing import CliRunner

from memee.cli import cli
from memee.engine.context_store import (
    age_label,
    briefing_contexts,
    ctx_token,
    dedupe_threads,
    list_contexts,
    mark_resolved,
    normalize_project,
    open_contexts,
    prune_contexts,
    resolve_context,
    short_id,
    write_context,
)
from memee.engine.quality_gate import run_quality_gate
from memee.engine.router import smart_briefing
from memee.storage.audit import ACTION_CONTEXT_AGE_OUT, ACTION_CONTEXT_SUPERSEDE
from memee.storage.models import AgentSession, AuditEvent, ContextBlob, Memory, Project


HANDOFF_TITLE = "TODO: finish the payments migration"
HANDOFF_BODY = (
    "Half-done. Alembic revision c3f9 applies, but the backfill for "
    "legacy rows is still commented out in migrate_orders(). Next step: "
    "run it against a copy of prod and check the null count."
)


def _run(coro):
    return asyncio.run(coro)


def _inject_session(monkeypatch, session):
    import memee.mcp_server as mod

    monkeypatch.setattr(mod, "_get_session", lambda: session)


# ── the point: the gate rejects this, the store accepts it ──


def test_quality_gate_would_reject_the_handoff(session):
    """Baseline. If this ever passes the gate, the context store is moot."""
    gate = run_quality_gate(
        session, HANDOFF_TITLE, HANDOFF_BODY, ["payments"], "lesson",
        source="llm",
    )
    assert not gate.accepted, (
        "the quality gate accepted a TODO — the premise of the context "
        "store (gate rejects in-progress work) no longer holds"
    )


def test_write_context_stores_what_the_gate_rejects(session):
    blob = write_context(
        session, HANDOFF_TITLE, HANDOFF_BODY, project="/tmp/payments-api",
    )
    assert blob.id
    assert blob.status == "open"
    assert blob.content == HANDOFF_BODY
    # Stored under the normalized key so /tmp and /private/tmp, "." and
    # the absolute path all land on one project.
    assert blob.project == normalize_project("/tmp/payments-api")


def test_write_context_never_calls_the_quality_gate(session, monkeypatch):
    """Not 'the gate happens to pass' — the gate is not on this path."""
    import memee.engine.quality_gate as qg

    def _boom(*a, **kw):  # pragma: no cover - only runs on regression
        raise AssertionError("context_store called run_quality_gate")

    monkeypatch.setattr(qg, "run_quality_gate", _boom)
    blob = write_context(session, HANDOFF_TITLE, HANDOFF_BODY)
    assert blob.status == "open"


def test_context_is_not_a_memory(session):
    write_context(session, HANDOFF_TITLE, HANDOFF_BODY)
    assert session.query(Memory).count() == 0
    assert session.query(ContextBlob).count() == 1


def test_write_context_needs_a_title_and_a_body(session):
    with pytest.raises(ValueError):
        write_context(session, "", HANDOFF_BODY)
    with pytest.raises(ValueError):
        write_context(session, HANDOFF_TITLE, "   ")


# ── sessions ──


def test_agent_session_is_upserted_not_duplicated(session):
    for i in range(3):
        write_context(
            session, f"{HANDOFF_TITLE} {i}", HANDOFF_BODY,
            project="/tmp/payments-api", agent="claude-code",
            client="claude-code", session_id="sess-abc",
        )
    rows = session.query(AgentSession).all()
    assert len(rows) == 1
    assert rows[0].id == "sess-abc"
    assert rows[0].source_agent == "claude-code"
    assert rows[0].status == "open"
    assert session.query(ContextBlob).count() == 3


def test_blob_without_a_session_id_is_still_stored(session):
    blob = write_context(session, HANDOFF_TITLE, HANDOFF_BODY)
    assert blob.session_id is None
    assert session.query(AgentSession).count() == 0


# ── listing + resolution ──


def test_list_and_resolve(session):
    a = write_context(session, HANDOFF_TITLE, HANDOFF_BODY, project="/tmp/a")
    b = write_context(session, "Second thing pending", "body", project="/tmp/b")

    assert {x.id for x in list_contexts(session)} == {a.id, b.id}
    assert [x.id for x in list_contexts(session, project="/tmp/a")] == [a.id]

    assert resolve_context(session, a.id).id == a.id
    assert resolve_context(session, short_id(a.id)).id == a.id
    assert resolve_context(session, ctx_token(a.id)).id == a.id
    assert resolve_context(session, "nosuchid") is None


def test_global_contexts_reach_every_project(session):
    scoped = write_context(session, HANDOFF_TITLE, HANDOFF_BODY, project="/tmp/a")
    everywhere = write_context(session, "Rotate the staging token", "body")

    ids = {b.id for b in open_contexts(session, project="/tmp/a")}
    assert ids == {scoped.id, everywhere.id}

    other = {b.id for b in open_contexts(session, project="/tmp/other")}
    assert other == {everywhere.id}


def test_resolved_contexts_drop_out_of_the_open_list(session):
    blob = write_context(session, HANDOFF_TITLE, HANDOFF_BODY, project="/tmp/a")
    mark_resolved(session, blob)

    assert open_contexts(session, project="/tmp/a") == []
    kept = list_contexts(session, project="/tmp/a", status="resolved")
    assert [b.id for b in kept] == [blob.id]
    # The body survives — a handoff that turned out wrong is worth reading.
    assert kept[0].content == HANDOFF_BODY


def test_normalize_project_folds_path_spellings_together():
    assert normalize_project("") == ""
    assert normalize_project("PaymentsAPI") == "PaymentsAPI"
    assert normalize_project("/tmp/../tmp/x") == normalize_project("/tmp/x")


def test_age_label_reads_like_a_briefing_line():
    now = datetime.now(timezone.utc)
    assert age_label(now, now) == "just now"
    assert age_label(now - timedelta(hours=5), now) == "5h ago"
    assert age_label(now - timedelta(days=3), now) == "3d ago"
    assert age_label(None) == "unknown age"


# ── auto-supersede (context store hygiene, 2026-09-24 audit) ──
#
# The audit found all 272 existing context_blobs open, often five-plus
# same-day handoffs on one thread ("Harbor Forge: …"). A new blob for the
# same project + thread should retire the older ones automatically.


def test_write_context_supersedes_same_session_same_project(session):
    a = write_context(
        session, "Migrate orders table", "step 1 done",
        project="/tmp/payments", session_id="sess-1",
    )
    b = write_context(
        session, "Backfill legacy rows", "step 2 done",
        project="/tmp/payments", session_id="sess-1",
    )
    session.refresh(a)
    assert a.status == "resolved"
    assert a.resolved_reason == f"superseded by {ctx_token(b.id)}"
    assert b.status == "open"

    events = (
        session.query(AuditEvent)
        .filter(AuditEvent.action == ACTION_CONTEXT_SUPERSEDE)
        .all()
    )
    assert any(e.memory_id == a.id for e in events)


def test_write_context_supersedes_shared_title_prefix(session):
    a = write_context(
        session, "Harbor Forge: fix spatial-clearance patch", "body 1",
        project="/tmp/qa-terrain",
    )
    b = write_context(
        session, "Harbor Forge: verify the QA terrain fix", "body 2",
        project="/tmp/qa-terrain",
    )
    c = write_context(
        session, "Harbor Forge: loading edges still visible", "body 3",
        project="/tmp/qa-terrain",
    )
    session.refresh(a)
    session.refresh(b)
    assert a.status == "resolved"
    assert b.status == "resolved"
    assert c.status == "open"
    assert ctx_token(c.id) in b.resolved_reason


def test_write_context_does_not_supersede_across_projects(session):
    a = write_context(session, "Harbor Forge: item one", "body", project="/tmp/a")
    b = write_context(session, "Harbor Forge: item two", "body", project="/tmp/b")
    session.refresh(a)
    assert a.status == "open"
    assert b.status == "open"


def test_write_context_does_not_supersede_generic_todo_prefix(session):
    """A bare 'TODO:'/'WIP:' prefix is not specific enough to be a thread —
    two unrelated to-dos must not silently close each other out."""
    a = write_context(session, "TODO: rotate the API key", "body", project="/tmp/x")
    b = write_context(session, "TODO: clean up staging data", "body", project="/tmp/x")
    session.refresh(a)
    assert a.status == "open"
    assert b.status == "open"


def test_write_context_does_not_supersede_unrelated_titles_same_project(session):
    a = write_context(session, "Rotate the staging token", "body", project="/tmp/x")
    b = write_context(session, "Fix the flaky CI job", "body", project="/tmp/x")
    session.refresh(a)
    assert a.status == "open"
    assert b.status == "open"


def test_write_context_does_not_supersede_global_blobs(session):
    """No project means "every project" — global blobs are left alone by
    auto-supersede, matching in that broad scope would be too aggressive."""
    a = write_context(session, "Harbor Forge: item one", "body", session_id="s1")
    b = write_context(session, "Harbor Forge: item two", "body", session_id="s1")
    session.refresh(a)
    assert a.status == "open"
    assert b.status == "open"


# ── age-out + thread dedup for briefings ──


def test_dedupe_threads_keeps_newest_per_thread(session):
    a = write_context(session, "Harbor Forge: one", "b", project="/tmp/qa")
    unrelated = write_context(session, "Something else entirely", "b", project="/tmp/qa")

    # `dedupe_threads` takes newest-first input and is a pure function over
    # whatever list it's handed — feed it a same-thread pair directly to
    # test it in isolation from write-time auto-supersede.
    assert dedupe_threads([unrelated, a]) == [unrelated, a]  # different threads: both kept

    b = ContextBlob(
        project=normalize_project("/tmp/qa"), title="Harbor Forge: two",
        content="c", status="open",
    )
    assert dedupe_threads([b, a]) == [b]  # same thread, b is "newer" (first)


def test_briefing_contexts_shows_newest_open_blob_per_thread(session, org):
    project = _register_project(session, org, path="/tmp/qa-terrain")
    write_context(
        session, "Harbor Forge: fix spatial-clearance patch", "body 1",
        project=project.path,
    )
    write_context(
        session, "Harbor Forge: verify the QA terrain fix", "body 2",
        project=project.path,
    )
    newest = write_context(
        session, "Harbor Forge: loading edges still visible", "body 3",
        project=project.path,
    )

    shown = briefing_contexts(session, project=project.path, limit=5)
    assert [b.id for b in shown] == [newest.id]

    brief = smart_briefing(session, project.path, task="continue the terrain work")
    assert brief.count("Harbor Forge") == 1


def test_briefing_contexts_hides_stale_open_blobs(session, org):
    project = _register_project(session, org, path="/tmp/stale")
    old = write_context(session, "Ancient handoff", HANDOFF_BODY, project=project.path)
    old.updated_at = datetime.now(timezone.utc) - timedelta(days=30)
    old.created_at = old.updated_at
    session.commit()

    shown = briefing_contexts(session, project=project.path, limit=5)
    assert shown == []
    # Still open and fully readable — age-out is display-only.
    assert old.status == "open"

    brief = smart_briefing(session, project.path, task="anything")
    assert "Open contexts:" not in brief


def test_briefing_contexts_respects_custom_max_age(session, org):
    project = _register_project(session, org, path="/tmp/custom-age")
    blob = write_context(session, "Recent-ish handoff", HANDOFF_BODY, project=project.path)
    blob.updated_at = datetime.now(timezone.utc) - timedelta(days=5)
    session.commit()

    assert briefing_contexts(session, project=project.path, max_age_days=14) == [blob]
    assert briefing_contexts(session, project=project.path, max_age_days=1) == []


def test_briefing_contexts_max_age_env_tunable(session, org, monkeypatch):
    project = _register_project(session, org, path="/tmp/env-age")
    blob = write_context(session, "Env-aged handoff", HANDOFF_BODY, project=project.path)
    blob.updated_at = datetime.now(timezone.utc) - timedelta(days=5)
    session.commit()

    monkeypatch.setenv("MEMEE_CONTEXT_MAX_AGE_DAYS", "1")
    assert briefing_contexts(session, project=project.path) == []
    monkeypatch.setenv("MEMEE_CONTEXT_MAX_AGE_DAYS", "30")
    assert briefing_contexts(session, project=project.path) == [blob]


# ── memee context prune ──


def test_prune_dry_run_reports_without_changing_anything(session):
    a = write_context(session, "Old and alone", HANDOFF_BODY, project="/tmp/prune")
    a.updated_at = datetime.now(timezone.utc) - timedelta(days=30)
    session.commit()

    result = prune_contexts(session, older_than_days=14, dry_run=True)
    assert result["dry_run"] is True
    assert result["aged_out"] == 1
    assert result["scanned"] == 1

    session.refresh(a)
    assert a.status == "open"  # dry run touched nothing


def test_prune_apply_ages_out_stale_open_blobs(session):
    a = write_context(session, "Old and alone", HANDOFF_BODY, project="/tmp/prune")
    a.updated_at = datetime.now(timezone.utc) - timedelta(days=30)
    session.commit()

    result = prune_contexts(session, older_than_days=14, dry_run=False)
    assert result["dry_run"] is False
    assert result["aged_out"] == 1

    session.refresh(a)
    assert a.status == "resolved"
    assert "aged out" in a.resolved_reason

    events = (
        session.query(AuditEvent)
        .filter(AuditEvent.action == ACTION_CONTEXT_AGE_OUT)
        .all()
    )
    assert any(e.memory_id == a.id for e in events)


def test_prune_apply_consolidates_a_backlog_thread(session):
    """Simulates the real incident: a thread of handoffs written before
    write-time auto-supersede existed, all left ``open`` forever. Built
    directly (not via ``write_context``) with explicit, well-separated
    timestamps, so the test doesn't depend on write-time auto-supersede's
    own timestamp side effects to establish "newest"."""
    now = datetime.now(timezone.utc)
    rows = []
    for i, (title, minutes_ago) in enumerate([
        ("SilentUboat beta visuals: iteration 1", 30),
        ("SilentUboat beta visuals: iteration 2", 20),
        ("SilentUboat beta visuals: iteration 3", 10),
    ]):
        blob = ContextBlob(
            project=normalize_project("/tmp/uboat"),
            title=title, content=f"body {i}", status="open",
            created_at=now - timedelta(minutes=minutes_ago),
            updated_at=now - timedelta(minutes=minutes_ago),
        )
        session.add(blob)
        rows.append(blob)
    session.commit()
    ids = [b.id for b in rows]

    result = prune_contexts(session, older_than_days=365, project="/tmp/uboat", dry_run=False)
    assert result["superseded"] == 2
    assert result["aged_out"] == 0

    fresh = {b.id: b for b in session.query(ContextBlob).filter(ContextBlob.id.in_(ids)).all()}
    assert fresh[ids[0]].status == "resolved"
    assert fresh[ids[1]].status == "resolved"
    assert fresh[ids[2]].status == "open"


def test_prune_scoped_to_one_project(session):
    a = write_context(session, "Stale in A", HANDOFF_BODY, project="/tmp/proj-a")
    b = write_context(session, "Stale in B", HANDOFF_BODY, project="/tmp/proj-b")
    for blob in (a, b):
        blob.updated_at = datetime.now(timezone.utc) - timedelta(days=30)
    session.commit()

    result = prune_contexts(
        session, older_than_days=14, project="/tmp/proj-a", dry_run=False,
    )
    assert result["aged_out"] == 1
    session.refresh(a)
    session.refresh(b)
    assert a.status == "resolved"
    assert b.status == "open"


def test_cli_context_prune_dry_run_then_apply(tmp_path, monkeypatch):
    runner = CliRunner()
    _patch_db(tmp_path, monkeypatch)
    runner.invoke(cli, ["init"])

    from memee.storage.database import get_session, init_db

    db_session = get_session(init_db())
    blob = write_context(
        db_session, "Old CLI handoff", HANDOFF_BODY, project="/tmp/cli-prune",
    )
    blob.updated_at = datetime.now(timezone.utc) - timedelta(days=30)
    db_session.commit()
    db_session.close()

    dry = runner.invoke(cli, ["context", "prune", "--older-than", "14d"])
    assert dry.exit_code == 0, dry.output
    assert "DRY RUN" in dry.output
    assert "1 aged out" in dry.output

    still_open = runner.invoke(cli, ["context", "list"])
    assert "Old CLI handoff" in still_open.output

    applied = runner.invoke(
        cli, ["context", "prune", "--older-than", "14d", "--apply"]
    )
    assert applied.exit_code == 0, applied.output
    assert "APPLIED" in applied.output
    assert "1 aged out" in applied.output

    gone = runner.invoke(cli, ["context", "list"])
    assert "Old CLI handoff" not in gone.output

    resolved = runner.invoke(cli, ["context", "list", "--status", "resolved"])
    assert "Old CLI handoff" in resolved.output
    assert "aged out" in resolved.output


# ── MCP surface ──


def test_mcp_context_write_read_list_round_trip(session, monkeypatch):
    from memee.mcp_server import context_list, context_read, context_write

    _inject_session(monkeypatch, session)

    written = json.loads(_run(context_write(
        title=HANDOFF_TITLE, content=HANDOFF_BODY, project="/tmp/payments-api",
    )))
    assert written["status"] == "written"
    handle = written["context"]["handle"]
    assert handle.startswith("[ctx:")

    one = json.loads(_run(context_read(context_id=handle)))
    assert one["status"] == "ok"
    assert one["context"]["content"] == HANDOFF_BODY

    listed = json.loads(_run(context_list(project="/tmp/payments-api")))
    assert listed["count"] == 1
    # Pointers only — the body is fetched with context_read.
    assert "content" not in listed["contexts"][0]
    assert listed["contexts"][0]["title"] == HANDOFF_TITLE

    open_for_project = json.loads(_run(context_read(project="/tmp/payments-api")))
    assert open_for_project["count"] == 1
    assert open_for_project["contexts"][0]["content"] == HANDOFF_BODY


def test_mcp_context_read_unknown_handle_is_readable(session, monkeypatch):
    from memee.mcp_server import context_read

    _inject_session(monkeypatch, session)
    payload = json.loads(_run(context_read(context_id="deadbeef")))
    assert payload["status"] == "not_found"
    assert "context_list" in payload["message"]


def test_mcp_context_write_rejects_an_empty_body(session, monkeypatch):
    from memee.mcp_server import context_write

    _inject_session(monkeypatch, session)
    payload = json.loads(_run(context_write(title=HANDOFF_TITLE, content="")))
    assert payload["status"] == "rejected"


def test_context_tools_are_core_not_admin(monkeypatch):
    import importlib

    import memee.mcp_server as ms

    monkeypatch.delenv(ms.ADMIN_ENV, raising=False)
    module = importlib.reload(ms)
    try:
        names = {t.name for t in asyncio.run(module.mcp.list_tools())}
        assert {"context_write", "context_read", "context_list"} <= names
        assert not {"context_write", "context_read", "context_list"} & module.ADMIN_TOOLS
    finally:
        monkeypatch.undo()
        importlib.reload(ms)


# ── briefing ──


def _register_project(session, org, path="/tmp/payments-api"):
    project = Project(
        organization_id=org.id, name="PaymentsAPI", path=path,
        stack=["Python"], tags=["python"],
    )
    session.add(project)
    session.commit()
    return project


def test_briefing_lists_open_contexts_as_pointers(session, org):
    project = _register_project(session, org)
    blob = write_context(
        session, HANDOFF_TITLE, HANDOFF_BODY, project=project.path,
    )

    brief = smart_briefing(session, project.path, task="continue the migration")

    assert "Open contexts:" in brief
    assert HANDOFF_TITLE in brief
    assert ctx_token(blob.id) in brief
    assert "ago" in brief or "just now" in brief
    # Pointer, not payload: the body stays out of the briefing.
    assert "migrate_orders()" not in brief


def test_briefing_drops_the_block_once_everything_is_resolved(session, org):
    project = _register_project(session, org)
    blob = write_context(
        session, HANDOFF_TITLE, HANDOFF_BODY, project=project.path,
    )
    mark_resolved(session, blob)

    brief = smart_briefing(session, project.path, task="continue the migration")
    assert "Open contexts:" not in brief


def test_briefing_without_contexts_is_unchanged(session, org):
    project = _register_project(session, org)
    brief = smart_briefing(session, project.path, task="write tests")
    assert "Open contexts:" not in brief


def test_open_contexts_respect_the_token_budget(session, org):
    project = _register_project(session, org)
    for i in range(6):
        write_context(
            session, f"Pending work item number {i}", HANDOFF_BODY,
            project=project.path,
        )

    brief = smart_briefing(
        session, project.path, task="continue", token_budget=120,
    )
    # Whatever fits, fits — the block must never blow the budget.
    rendered_tokens = len(brief) // 4
    assert rendered_tokens <= 120 * 1.2, brief


def test_briefing_survives_a_broken_context_store(session, org, monkeypatch):
    """Layer 0.6 is best-effort: a partial schema must not cost the brief."""
    import memee.engine.context_store as cs

    project = _register_project(session, org)

    def _boom(*a, **kw):
        raise RuntimeError("no such table: context_blobs")

    monkeypatch.setattr(cs, "open_contexts", _boom)
    brief = smart_briefing(session, project.path, task="write tests")
    assert "memories" in brief  # footer rendered, briefing intact


# ── CLI ──


def _patch_db(tmp_path, monkeypatch):
    db_path = tmp_path / "context.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    return db_path


def _cli_seed(runner, tmp_path, monkeypatch):
    _patch_db(tmp_path, monkeypatch)
    runner.invoke(cli, ["init"])

    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    blob = write_context(
        session, HANDOFF_TITLE, HANDOFF_BODY, project="/tmp/payments-api",
        agent="claude-code", session_id="sess-cli",
    )
    handle = short_id(blob.id)
    session.close()
    return handle


def test_cli_context_list_shows_the_handle(tmp_path, monkeypatch):
    runner = CliRunner()
    handle = _cli_seed(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["context", "list"])
    assert result.exit_code == 0, result.output
    assert handle in result.output
    assert HANDOFF_TITLE in result.output
    assert "/tmp/payments-api" in result.output


def test_cli_context_show_prints_the_body(tmp_path, monkeypatch):
    runner = CliRunner()
    handle = _cli_seed(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["context", "show", handle])
    assert result.exit_code == 0, result.output
    assert "migrate_orders()" in result.output
    assert "status=open" in result.output
    assert "claude-code" in result.output


def test_cli_context_show_json(tmp_path, monkeypatch):
    runner = CliRunner()
    handle = _cli_seed(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["context", "show", handle, "--format", "json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["title"] == HANDOFF_TITLE
    assert payload["content"] == HANDOFF_BODY


def test_cli_context_resolve_closes_it_out(tmp_path, monkeypatch):
    runner = CliRunner()
    handle = _cli_seed(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["context", "resolve", handle])
    assert result.exit_code == 0, result.output
    assert "Resolved" in result.output

    listed = runner.invoke(cli, ["context", "list"])
    assert "No open contexts" in listed.output

    still_there = runner.invoke(cli, ["context", "list", "--status", "resolved"])
    assert handle in still_there.output


def test_cli_context_show_unknown_handle_errors_cleanly(tmp_path, monkeypatch):
    runner = CliRunner()
    _cli_seed(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["context", "show", "deadbeef"])
    assert result.exit_code == 1
    assert "no unique context" in result.output
    assert "Traceback" not in result.output


def test_context_blobs_are_brain_scoped(session, monkeypatch):
    """A handoff written under one brain must be invisible under another —
    a brain can be a different tenant on a shared DB (loop iter 8, agent W)."""
    from memee.engine.context_store import resolve_context
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "alpha")
    ensure_brain(session, "beta")
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "alpha")
    blob = write_context(session, "Alpha handoff",
                         "in-progress work in the alpha brain",
                         project="/p", agent="a")
    session.commit()
    handle = blob.id

    monkeypatch.setenv("MEMEE_BRAIN", "beta")
    assert list_contexts(session, status=None) == [], "handoff leaked cross-brain"
    assert resolve_context(session, handle) is None, "resolved another brain's blob"

    monkeypatch.setenv("MEMEE_BRAIN", "alpha")
    assert [b.title for b in list_contexts(session, status=None)] == ["Alpha handoff"]
    assert resolve_context(session, handle) is not None
