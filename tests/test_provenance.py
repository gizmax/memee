"""v2.4.19 (plan 1.6) — every write records who made it.

``Memory.source_agent`` / ``source_session`` have existed since v0.1 and
only the demo generator ever filled them, so `memee why`, the citation
footer, and the REST provenance endpoints reported "unknown agent" for
every real row. These tests pin the three write surfaces: CLI, MCP
tools, pack install.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner
from starlette.testclient import TestClient

from memee import provenance
from memee.cli import cli
from memee.storage.models import Memory


def _patch_db(tmp_path):
    """Point the CLI at an isolated DB (same shape as tests/test_cli.py)."""
    from memee import config

    db_path = tmp_path / "prov.db"
    config.settings = config.Settings(db_path=db_path)
    return db_path


def _session(db_path):
    from memee.storage.database import get_engine, get_session, init_db

    return get_session(init_db(get_engine(db_path)))


# ── Resolution helpers ──


def test_agent_defaults_per_surface(monkeypatch):
    monkeypatch.delenv(provenance.AGENT_ENV, raising=False)
    assert provenance.current_agent() == "cli"
    assert provenance.current_agent("mcp") == "mcp"

    monkeypatch.setenv(provenance.AGENT_ENV, "night-fleet")
    assert provenance.current_agent() == "night-fleet"


def test_session_env_precedence(monkeypatch):
    for env in provenance.SESSION_ENVS:
        monkeypatch.delenv(env, raising=False)
    assert provenance.current_session() == ""

    monkeypatch.setenv("CLAUDE_SESSION_ID", "claude-abc")
    assert provenance.current_session() == "claude-abc"
    # MEMEE_SESSION is checked first — an explicit override wins.
    monkeypatch.setenv("MEMEE_SESSION", "memee-xyz")
    assert provenance.current_session() == "memee-xyz"


def test_stamp_never_overwrites_an_explicit_value(monkeypatch):
    monkeypatch.setenv(provenance.AGENT_ENV, "env-agent")
    memory = Memory(type="pattern", title="t", content="c")
    memory.source_agent = "pack:python-web"
    memory.source_session = "already-set"

    provenance.stamp(memory)
    assert memory.source_agent == "pack:python-web"
    assert memory.source_session == "already-set"


def test_mcp_client_info_is_safe_outside_a_request():
    """No request context → empty strings, never an exception."""
    from memee.mcp_server import mcp

    assert provenance.mcp_client_info(mcp) == ("", "")


# ── CLI writes ──


@pytest.mark.parametrize(
    "argv,expected_title",
    [
        (
            ["record", "pattern", "Timeout on outbound API calls",
             "-t", "python,api",
             "-c", "requests.get(url, timeout=10) keeps a hung peer from "
                   "blocking the worker forever"],
            "Timeout on outbound API calls",
        ),
        (
            ["warn", "Unbounded retry loop on 5xx responses",
             "--trigger", "a retry wrapper without a ceiling",
             "--consequence", "the upstream outage becomes a self-inflicted DDoS",
             "--alternative", "cap at 3 attempts with jittered backoff"],
            "Unbounded retry loop on 5xx responses",
        ),
        (
            ["decide", "SQLite", "--over", "Postgres",
             "--reason", "single-user product, zero-config install matters more "
                         "than concurrent writers"],
            "Decision: SQLite over Postgres",
        ),
    ],
    ids=["record", "warn", "decide"],
)
def test_cli_writes_carry_provenance(tmp_path, monkeypatch, argv, expected_title):
    db_path = _patch_db(tmp_path)
    monkeypatch.delenv(provenance.AGENT_ENV, raising=False)
    monkeypatch.setenv("CLAUDE_SESSION_ID", "session-from-harness")

    runner = CliRunner()
    runner.invoke(cli, ["init"])
    result = runner.invoke(cli, argv)
    assert result.exit_code == 0, result.output

    session = _session(db_path)
    try:
        memory = session.query(Memory).filter_by(title=expected_title).one()
        assert memory.source_agent == "cli"
        assert memory.source_session == "session-from-harness"
    finally:
        session.close()


def test_cli_agent_label_comes_from_env(tmp_path, monkeypatch):
    db_path = _patch_db(tmp_path)
    monkeypatch.setenv(provenance.AGENT_ENV, "phone-cli")

    runner = CliRunner()
    runner.invoke(cli, ["init"])
    result = runner.invoke(
        cli,
        ["record", "pattern", "Batch writes behind one transaction",
         "-t", "sqlite,performance",
         "-c", "One BEGIN IMMEDIATE around the loop beats a commit per row "
               "under SQLite's writer lock"],
    )
    assert result.exit_code == 0, result.output

    session = _session(db_path)
    try:
        memory = session.query(Memory).order_by(Memory.created_at.desc()).first()
        assert memory.source_agent == "phone-cli"
    finally:
        session.close()


# ── MCP writes ──


def _mcp_call(tool: str, arguments: dict, client_name: str = "pytest-client"):
    """Drive a tool call through the real streamable-HTTP transport.

    Going through the transport (rather than calling the coroutine) is
    the point: provenance reads ``clientInfo`` off the live MCP session,
    which only exists inside a request context.
    """
    from memee import serve_http as sh

    app = sh.build_http_app(token="", allowed_hosts=["testserver"])
    headers = {"Accept": "application/json, text/event-stream"}
    with TestClient(app) as client:
        init = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": client_name, "version": "1.0"},
                },
            },
            headers=headers,
        )
        assert init.status_code == 200
        headers["mcp-session-id"] = init.headers["mcp-session-id"]
        client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=headers,
        )
        resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    payload = [
        json.loads(line[len("data: "):])
        for line in resp.text.splitlines()
        if line.startswith("data: ")
    ][-1]
    return json.loads(payload["result"]["content"][0]["text"])


def _mcp_session():
    import memee.mcp_server as ms

    return ms._get_session()


def test_mcp_record_stamps_the_client_name(monkeypatch):
    monkeypatch.delenv(provenance.AGENT_ENV, raising=False)

    result = _mcp_call(
        "memory_record",
        {
            "type": "pattern",
            "title": "Idempotency keys on payment retries",
            "content": "Send a stable idempotency key so a retried charge "
                       "settles once, not twice.",
            "tags": "payments,api",
        },
        client_name="claude-code",
    )
    assert result["status"] == "recorded", result

    session = _mcp_session()
    try:
        memory = session.get(Memory, result["memory"]["id"])
        assert memory.source_agent == "claude-code"
        assert memory.source_session
    finally:
        session.close()


def test_mcp_antipattern_and_decision_stamp_provenance(monkeypatch):
    monkeypatch.delenv(provenance.AGENT_ENV, raising=False)

    ap = _mcp_call(
        "antipattern_record",
        {
            "title": "Secrets committed to the repository history",
            "trigger": "an API key pasted into a config file",
            "consequence": "the key stays in git history after the fix commit",
            "alternative": "read from the environment; rotate anything leaked",
            "severity": "high",
            "tags": "security,git",
        },
        client_name="osaurus",
    )
    decision = _mcp_call(
        "decision_record",
        {
            "chosen": "streamable-http",
            "title": "Streamable HTTP over SSE for the remote transport",
            "alternatives": json.dumps(
                [{"name": "sse", "reason_rejected": "deprecated in the spec"}]
            ),
        },
        client_name="osaurus",
    )

    session = _mcp_session()
    try:
        for payload, key in ((ap, "anti_pattern"), (decision, "decision")):
            assert payload["status"] == "recorded", payload
            memory_id = payload[key]["memory_id"]
            memory = session.get(Memory, memory_id)
            assert memory.source_agent == "osaurus", payload
    finally:
        session.close()


def test_memee_agent_env_overrides_the_client_name(monkeypatch):
    """An operator labelling a fleet beats the client's self-report."""
    monkeypatch.setenv(provenance.AGENT_ENV, "gpu-worker")

    result = _mcp_call(
        "memory_record",
        {
            "type": "lesson",
            "title": "vLLM warm-up dominates first-request latency",
            "content": "The first request after container start pays 6-8 "
                       "minutes of weight loading; probe before routing traffic.",
            "tags": "inference,ops",
        },
        client_name="claude-code",
    )
    assert result["status"] == "recorded", result

    session = _mcp_session()
    try:
        memory = session.get(Memory, result["memory"]["id"])
        assert memory.source_agent == "gpu-worker"
    finally:
        session.close()


# ── Pack install ──


def test_pack_install_attributes_rows_to_the_pack(session, tmp_path, monkeypatch):
    """Imported rows are attributable to the pack, not to the installer."""
    from memee.engine.packs import export_pack, install_pack
    from memee.storage.database import get_engine, get_session, init_db

    monkeypatch.setattr("memee.engine.packs.LEDGER_PATH", tmp_path / "packs.json")
    title = "Connection pooling for chatty services"
    session.add(
        Memory(
            type="pattern",
            title=title,
            content=(
                "Reuse one pool per process; a per-request connection spends "
                "more time in TLS handshakes than in queries."
            ),
            tags=["python", "database"],
            maturity="canon",
            confidence_score=0.9,
            source_type="human",
            source_agent="cli",
        )
    )
    session.commit()

    exported = export_pack(
        session, name="seedy", version="1.0.0",
        title="Provenance fixture pack", out=tmp_path,
    )

    receiver = get_session(init_db(get_engine(tmp_path / "receiver.db")))
    try:
        result = install_pack(receiver, exported.out_path, allow_unsigned=True)
        assert result.imported >= 1
        imported = receiver.query(Memory).filter(Memory.title == title).one()
        assert imported.source_agent == "pack:seedy"
    finally:
        receiver.close()
