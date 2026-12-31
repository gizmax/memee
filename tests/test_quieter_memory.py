"""Forgiving tool arguments, opening briefing + quiet group, honest use counts,
handoff cap, git worktrees as one project."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from memee.engine import brief_trim
from memee.mcp_args import normalize
from memee.storage.models import ContextBlob, Memory, Project

NOW = datetime.now(timezone.utc)


# ── Tool arguments ──


@pytest.fixture
def srv(session, org, monkeypatch):
    from memee import mcp_server

    monkeypatch.setattr(mcp_server, "_get_session", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)
    return mcp_server


def _call(srv, name, args):
    out = asyncio.run(srv.mcp.call_tool(name, args))
    blocks = out[0] if isinstance(out, tuple) else out
    return json.loads(blocks[0].text), [b.text for b in blocks[1:]]


def test_decision_keeps_its_project_reason_and_tags(srv, session, org):
    session.add(Project(organization_id=org.id, name="Orbita", path="/work/Orbita"))
    session.commit()
    got, notes = _call(srv, "decision_record", {
        "decision": "Trial lasts seven days", "reasoning": "two days were too short",
        "project": "Orbita", "tags": ["trial", "pricing"], "mood": "good",
        "alternatives": [{"name": "two days"}],
    })
    m = session.get(Memory, got["decision"]["memory_id"])
    assert m.title == "Trial lasts seven days" and "too short" in m.content
    assert set(m.tags) == {"decision", "trial", "pricing"}
    assert [p.project.name for p in m.projects] == ["Orbita"]
    assert "mood" in notes[0]


def test_names_are_mapped_but_never_overwrite():
    props = {k: {"type": "string"} for k in ("type", "title", "content", "project_path", "tags")}
    args, unknown = normalize(
        "memory_record", {"content": "kept", "body": "other", "project": "X"}, props)
    assert args["content"] == "kept" and args["project_path"] == "X"
    assert unknown == ["body"] and args["title"] == "kept" and args["type"] == "observation"


def test_schema_is_unchanged_for_clients(srv):
    tools = {t.name: t for t in asyncio.run(srv.mcp.list_tools())}
    props = tools["decision_record"].inputSchema["properties"]
    assert "rationale" in props and "reasoning" not in props


# ── Opening briefing and the quiet group ──


def test_groups_are_fixed_and_about_the_asked_size():
    ids = [f"s{i}" for i in range(1000)]
    quiet = [s for s in ids if brief_trim.is_quiet_session(s, 50)]
    assert 440 < len(quiet) < 560
    assert quiet == [s for s in ids if brief_trim.is_quiet_session(s, 50)]
    assert not any(brief_trim.is_quiet_session(s, 0) for s in ids)
    assert not brief_trim.is_quiet_session("", 100)
    assert brief_trim.quiet_percent("junk") == 0


def test_quiet_conversation_gets_the_opening_briefing_only(session, org, monkeypatch):
    from memee import cli
    from memee.engine.telemetry import record_briefing_event

    monkeypatch.setenv("MEMEE_TELEMETRY", "1")
    budgets = []

    def brief(s, path, *, task, token_budget, **k):
        budgets.append(token_budget)
        return "- something"

    monkeypatch.setattr("memee.engine.router.smart_briefing", brief)
    monkeypatch.setattr(cli, "_gather_prepends", lambda **k: [])

    def ask(sid, quiet):
        return cli._render_brief(session, session.get_bind(), "/work/x", "deploy window",
                                 200, "compact", True, is_hook=True, hook_session=sid,
                                 hook_event="UserPromptSubmit", quiet_percent=quiet)

    assert ask("a", 100) and budgets == [brief_trim.DEFAULT_OPENING_TOKENS]
    record_briefing_event(session, "deploy window", 1, briefing_text="x", session_id="a")
    assert ask("a", 100) == "" and len(budgets) == 1
    assert ask("a", 0) and budgets[-1] == 200


# ── What counts as a use ──


def test_an_agents_own_note_is_not_a_use(session, org, tmp_path):
    from memee.engine import transcript as t
    from memee.engine.quiet_eval import compare

    old, own = (Memory(type="decision", title=f"Decision number {i}", content="because of x",
                       tags=["x"], created_at=NOW - timedelta(days=2)) for i in "ab")
    session.add_all([old, own])
    session.commit()
    say = {"type": "assistant", "timestamp": NOW.isoformat(), "message": {
        "role": "assistant", "content": [{"type": "text", "text":
            f"Per [mem:{old.id[:8]}] and my [mem:{own.id[:8]}]"}]}}
    receipt = {"type": "user", "message": {"role": "user", "content": [{
        "type": "tool_result", "tool_use_id": "1", "content": [{"type": "text", "text": json.dumps(
            {"status": "recorded", "decision": {"memory_id": own.id}})}]}]}}
    ask = {"type": "user", "message": {"role": "user", "content": "Please look at the release"}}
    path = tmp_path / "proj" / "conv.jsonl"
    path.parent.mkdir()
    path.write_text("\n".join(json.dumps(r) for r in (ask, receipt, ask, say, ask)))

    assert t.recorded_here(path) == {own.id}
    groups = compare(session, percent=0, root=tmp_path)
    assert groups["lines"]["conversations"] == 1 and groups["lines"]["used"] == 1
    count, ids = t._confirm_transcript_citations(
        session, t.parse_transcript(path), own=t.recorded_here(path))
    assert count == 1 and ids == {old.id}


# ── Handoffs and worktrees ──


def test_a_project_keeps_its_newest_handoffs(session, org, monkeypatch):
    from memee.engine.context_store import prune_contexts

    monkeypatch.setenv("MEMEE_CONTEXT_MAX_PER_PROJECT", "2")
    for i in range(6):
        at = NOW - timedelta(days=i)
        session.add(ContextBlob(project="Game" if i % 2 else "/work/Game", title=f"Step {i} zz{i}",
                                content="x", status="open", created_at=at, updated_at=at))
    session.commit()
    assert prune_contexts(session, dry_run=False)["superseded"] == 4
    left = session.query(ContextBlob).filter_by(status="open").all()
    assert sorted(b.title[:6] for b in left) == ["Step 0", "Step 1"]


def test_a_linked_worktree_is_the_same_project(tmp_path):
    from memee.storage.projects import worktree_main

    main, linked = tmp_path / "Game", tmp_path / "Game-0.4.9"
    (main / ".git" / "worktrees" / "Game-0.4.9").mkdir(parents=True)
    linked.mkdir()
    (linked / ".git").write_text(f"gitdir: {main}/.git/worktrees/Game-0.4.9\n")
    assert worktree_main(str(linked)) == str(main)
    assert worktree_main(str(main)) == str(main) and worktree_main("/nope") == "/nope"


def test_a_merged_project_is_not_registered_again(session, org, tmp_path, monkeypatch):
    from memee.storage.projects import find_project, merge_projects, resolve_project

    monkeypatch.setattr("memee.storage.projects.is_scratch_path", lambda p: False)
    monkeypatch.setattr("memee.engine.behavioral._is_scratch", lambda p: False)
    dirs = [tmp_path / n for n in ("Game", "Game-loop", "Older")]
    for d in dirs:
        (d / ".git").mkdir(parents=True)
    game, loop, older = (Project(organization_id=org.id, name=d.name, path=str(d)) for d in dirs)
    session.add_all([game, loop, older])
    session.commit()
    merge_projects(session, older, loop, apply=True)
    merge_projects(session, loop, game, apply=True)
    session.commit()
    for value in (str(dirs[1]), str(dirs[2]), "Game-loop", "older"):
        assert resolve_project(session, value).id == game.id
    monkeypatch.chdir(dirs[0])
    assert find_project(session, "No such project") is None
    assert session.query(Project).count() == 1
