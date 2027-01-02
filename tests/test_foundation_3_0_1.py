"""The foundation fixes of 3.0.1: each test is a fault found on a real install."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import stat
from pathlib import Path

import pytest
from click.testing import CliRunner

from memee import doctor
from memee.storage.models import AgentSession, AuditEvent, ContextBlob, Memory


@pytest.fixture
def no_model(monkeypatch):
    from memee.engine import embeddings

    monkeypatch.setattr(embeddings, "embed_memory_text", lambda *a, **k: [])


# ── Claude Code sees the server ──


def _claude_home() -> Path:
    home = Path.home()
    (home / ".claude").mkdir(exist_ok=True)
    return home


def test_claude_code_is_registered_where_it_reads_servers():
    home = _claude_home()
    settings = home / ".claude" / "settings.json"
    settings.write_text(json.dumps({
        "permissions": {"allow": ["x"]},
        "mcpServers": {"memee": {"command": "memee", "args": ["serve"]}},
    }))
    main = home / ".claude.json"
    main.write_text(json.dumps({"oauthAccount": {"n": "Ž"}, "mcpServers": {"other": {}}}))
    main.chmod(0o600)
    row = next(t for t in doctor.detect_ai_tools() if t["id"] == "claude_code")
    assert row["configured"] is False  # the old place does not count

    assert doctor.configure_tool("claude_code")

    data = json.loads(main.read_text(encoding="utf-8"))
    assert set(data["mcpServers"]) == {"other", "memee"}
    assert data["oauthAccount"] == {"n": "Ž"}
    assert stat.S_IMODE(main.stat().st_mode) == 0o600
    assert json.loads(settings.read_text()) == {"permissions": {"allow": ["x"]}}
    row = next(t for t in doctor.detect_ai_tools() if t["id"] == "claude_code")
    assert row["configured"] is True


def test_a_linked_config_stays_a_link(tmp_path):
    home = _claude_home()
    real = tmp_path / "dotfiles.json"
    real.write_text("{}")
    (home / ".claude.json").symlink_to(real)
    doctor.configure_tool("claude_code")
    assert (home / ".claude.json").is_symlink()
    assert "memee" in json.loads(real.read_text())["mcpServers"]


# ── A conversation has one id, and only its own ──


class _Server:
    def __init__(self, meta=None, headers=None, path="/mcp"):
        from types import SimpleNamespace as NS

        request = None if headers is None else NS(headers=headers, url=NS(path=path))
        ctx = NS(
            request_context=NS(
                request_id=4, request=request,
                meta=None if meta is None else NS(model_dump=lambda: meta)),
            session=NS(client_params=NS(clientInfo=NS(name="codex-mcp-client"))),
        )
        self.get_context = lambda: ctx


THREAD = "01a2d4d7-6b25-7d30-a4c4-8be9f6e92982"


@pytest.mark.parametrize("meta", [
    {"threadId": THREAD}, {"x-codex-turn-metadata": {"thread_id": THREAD}},
])
def test_codex_names_its_thread(meta):
    from memee.provenance import mcp_client_info

    assert mcp_client_info(_Server(meta)) == ("codex-mcp-client", THREAD)


def test_claude_code_names_its_session_in_the_environment(monkeypatch):
    from memee.provenance import mcp_session

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "05707684-7091-471b-b059-670821bf2637")
    assert mcp_session(_Server({"progressToken": 4})).startswith("05707684")


def test_without_a_name_the_connection_counts_never_the_request_number():
    from memee.provenance import mcp_session

    assert mcp_session(_Server(headers={"mcp-session-id": "abc-http"})) == "abc-http"
    alone = mcp_session(_Server())
    assert alone.startswith("stdio-") and alone == mcp_session(_Server())


def test_a_shared_server_forgets_who_started_it(monkeypatch):
    from memee.provenance import current_session, forget_inherited_session

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "somebody-else")
    forget_inherited_session()
    assert current_session() == ""


def test_old_request_numbers_are_dropped(session):
    from memee.engine.dream import _drop_request_numbers

    body = "long enough body because it matters"
    a = Memory(title="Counted by request", content=body, type="lesson", source_session="4")
    b = Memory(title="Real conversation id", content=body, type="lesson", source_session=THREAD)
    session.add_all([a, b, AgentSession(id="4"), AgentSession(id=THREAD)])
    session.flush()
    blob = ContextBlob(title="Half done", content="x", project="p", session_id="4")
    session.add(blob)
    session.commit()
    before = a.updated_at
    assert _drop_request_numbers(session) == 1
    session.commit()
    session.expire_all()
    assert (a.source_session, b.source_session, blob.session_id) == (None, THREAD, None)
    assert a.updated_at == before
    assert [s.id for s in session.query(AgentSession)] == [THREAD]
    assert _drop_request_numbers(session) == 0


def test_every_record_tool_leaves_an_audit_line(session, no_model, monkeypatch):
    from memee import mcp_server
    from memee.storage.database import get_session

    monkeypatch.setattr(
        mcp_server, "_get_session", lambda: get_session(session.get_bind()))

    asyncio.run(mcp_server.decision_record(
        chosen="SQLite", title="Storage for the offline reader",
        rationale="one file, no server to run"))
    asyncio.run(mcp_server.antipattern_record(
        title="Writing to the cache while it is read", trigger="a second process starts",
        consequence="half a record is served", alternative="write a new file and rename it",
        tags="cache"))
    session.expire_all()
    rows = {m.type: m for m in session.query(Memory)}
    assert {e.memory_id for e in session.query(AuditEvent).filter_by(action="record")} == {
        m.id for m in rows.values()}
    warning = rows["anti_pattern"]
    assert warning.source_type == "llm"
    assert warning.confidence_score == rows["decision"].confidence_score


# ── Machine traffic is not the start of a session ──


def test_a_prompt_without_words_of_the_user_shows_nothing(monkeypatch):
    from memee import cli, hook_client

    asked = []
    monkeypatch.setattr(hook_client, "ask_server", lambda body: asked.append(body) or "")
    monkeypatch.setattr(hook_client, "run_in_process", lambda *a: asked.append(a))
    monkeypatch.setattr(hook_client, "_arm_deadline", lambda: None)
    payload = {"session_id": "s", "transcript_path": "/x", "prompt": ""}
    monkeypatch.setattr(hook_client, "_read_stdin", lambda: json.dumps(
        {**payload, "hook_event_name": "UserPromptSubmit"}))
    assert hook_client.main([]) == 0 and asked == []
    monkeypatch.setattr(hook_client, "_read_stdin", lambda: json.dumps(
        {**payload, "hook_event_name": "SessionStart"}))
    hook_client.main([])
    assert len(asked) == 1

    shown = []
    monkeypatch.setattr(cli, "_render_brief", lambda *a, **k: shown.append(1) or "text")
    note = ("<task-notification><summary>Background command finished building the "
            "database migration</summary></task-notification>")
    for event, expected in (("UserPromptSubmit", 0), ("SessionStart", 1)):
        out = CliRunner().invoke(cli.cli, ["brief", "--format", "compact"], input=json.dumps(
            {**payload, "prompt": note, "hook_event_name": event}))
        assert out.exit_code == 0, out.output
        assert len(shown) == expected


# ── The nightly pass ──


def test_others_can_write_while_the_dream_waits_for_a_model(
        session, db_engine, monkeypatch, no_model):
    from memee.engine import decompose, dedup_judge
    from memee.engine.dream import run_dream_cycle

    monkeypatch.setenv("MEMEE_DREAM_LLM", "1")
    vec = [1.0] + [0.0] * 255
    near = [0.88, 0.475] + [0.0] * 254
    for title, v in (("Pool connections to the database", vec),
                     ("Keep a reserve of open sockets", near)):
        session.add(Memory(title=title, content=f"{title} because opening one is slow",
                           type="lesson", tags=["db"], embedding=v))
    session.add(Memory(
        title="Synthesis of 12 conversations about shipping", type="lesson",
        content="## Key decisions\n- Ship on Mondays because support is awake then\n"
                "- Keep two rollbacks ready because restores are slow\n",
        tags=["consolidated", "import"]))
    session.commit()
    asked = []

    def model(kind, answer):
        def call(*a, **k):
            other = sqlite3.connect(db_engine.url.database, timeout=0)
            other.execute("BEGIN IMMEDIATE")  # raises when the dream holds the lock
            other.rollback()
            other.close()
            asked.append(kind)
            return answer
        return call

    monkeypatch.setattr(dedup_judge, "endpoint_reachable", lambda **k: True)
    monkeypatch.setattr(dedup_judge, "judge_pair", model("pair", True))
    monkeypatch.setattr(decompose, "_statements_llm", model("blob", None))
    stats = run_dream_cycle(session)
    assert stats["errors"] == []
    assert set(asked) == {"pair", "blob"}
    assert stats["llm_duplicates_merged"] == 1


def test_a_dead_judge_ends_the_run(session, monkeypatch):
    from memee.engine import dedup_judge

    calls = []
    rows = [Memory(title=f"Note number {i}", content="body", type="lesson") for i in range(9)]
    session.add_all(rows)
    session.commit()
    monkeypatch.setattr(dedup_judge, "find_grey_band_memory_pairs", lambda *a, **k: [
        {"a": rows[i], "b": rows[i + 1], "cosine": 0.9, "cached": None} for i in range(8)])
    monkeypatch.setattr(dedup_judge, "endpoint_reachable", lambda **k: True)
    monkeypatch.setattr(dedup_judge, "judge_pair", lambda *a, **k: calls.append(1))
    assert dedup_judge.run_memory_dedup_judge(session, apply=True)["endpoint_unreachable"]
    assert len(calls) == 3


def test_a_failed_step_is_reported_and_the_rest_runs(session, monkeypatch, no_model):
    from memee import cli
    from memee.engine import context_store, stage_auto

    def boom(*a, **k):
        raise RuntimeError("disk I/O error")

    ran = []
    monkeypatch.setattr(stage_auto, "auto_stage", boom)
    monkeypatch.setattr(context_store, "prune_contexts", lambda *a, **k: ran.append(1) or {
        "superseded": 0, "aged_out": 0})
    out = CliRunner().invoke(cli.cli, ["dream"])
    assert out.exit_code == 1 and ran == [1]
    assert "staging: RuntimeError: disk I/O error" in out.output
    last = doctor.get_schedule_health()["last"]
    assert last["errors"] == ["staging: RuntimeError: disk I/O error"]


# ── Briefings that survive being cut ──


def test_the_notes_for_the_task_come_first_and_get_room(session, monkeypatch):
    from memee import mcp_server
    from memee.engine import profile, router

    seen = {}

    def brief(_s, _p, task="", token_budget=None):
        seen["budget"] = token_budget
        return ("Critical anti-patterns in scope:\n  ✗ warn\n\nOpen contexts:\n  ○ half\n\n"
                'For "add a column":\n  ✓ [mem:aaaaaaaa] note\n\n[3 memories]')

    monkeypatch.setattr(router, "smart_briefing", brief)
    monkeypatch.setattr(profile, "pinned_block", lambda *a, **k: "About you:\n→ x")
    text = mcp_server._compute_briefing(session, "", "add a column", 220)
    assert seen["budget"] == mcp_server.MIN_TASK_BUDGET
    order = [text.index(w) for w in ('For "', "Critical", "Open contexts", "[3 mem", "About you")]
    assert order == sorted(order)
    mcp_server._compute_briefing(session, "", "add a column", 0)
    assert seen["budget"] is None
    assert mcp_server._compute_briefing(session, "", "", 220).startswith("About you")


