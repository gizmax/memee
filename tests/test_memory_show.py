"""v2.4.19 — `memee show <hash>` + MCP `memory_get(memory_id)`.

docs/one-memory-plan.md item 1.2. Briefing bullets carry a title, an
excerpt, and a ``[mem:abc12345]`` handle; before this there was no way
to follow that handle to the *content*. ``memee cite`` answers "where
did this come from" (lineage only) — these two answer "what does it
actually say", and both read the same ``citations.describe()`` payload
so CLI and agent never disagree.

Coverage:
  * body + metadata + provenance + lineage render (text and JSON);
  * anti-pattern and decision detail blocks;
  * hash-prefix resolution matches ``memee cite`` (short hash, dashed
    prefix, full UUID, bracketed token);
  * unknown / ambiguous prefix produces a readable error, not a stack
    trace, on both surfaces;
  * a handle lifted straight out of a briefing round-trips.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

from click.testing import CliRunner

from memee.cli import cli
from memee.engine.citations import describe, short_hash
from memee.storage.models import (
    AntiPattern,
    Decision,
    MaturityLevel,
    Memory,
    MemoryType,
    MemoryValidation,
    Project,
    ProjectMemory,
)


BODY = (
    "Parsing user-supplied arithmetic with eval() hands the interpreter "
    "to the caller.\n\n"
    "Why: eval executes arbitrary expressions, including attribute "
    "traversal to os.system.\n"
    "When: any expression that crosses a trust boundary. Use "
    "ast.literal_eval, or a real expression parser."
)


def _patch_db(tmp_path, monkeypatch):
    db_path = tmp_path / "show.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    return db_path


def _seed(session, org_id):
    """Anti-pattern with a full provenance + lineage trail."""
    now = datetime.now(timezone.utc)
    proj = Project(
        organization_id=org_id, name="PaymentsAPI",
        path="/tmp/payments-api", stack=["Python"], tags=["python"],
    )
    session.add(proj)
    session.flush()

    m = Memory(
        organization_id=org_id,
        type=MemoryType.ANTI_PATTERN.value,
        title="eval() on user-supplied input executes arbitrary code",
        content=BODY,
        tags=["python", "security", "eval"],
        confidence_score=0.94,
        quality_score=4.5,
        maturity=MaturityLevel.CANON.value,
        source_type="human",
        source_agent="claude-code",
        source_model="sonnet",
        source_url="https://github.com/gizmax/memee/pull/47",
        created_at=now - timedelta(days=15),
        last_validated_at=now - timedelta(days=5),
        project_count=5,
        validation_count=12,
    )
    session.add(m)
    session.flush()
    session.add(AntiPattern(
        memory_id=m.id,
        severity="critical",
        trigger="needing to parse user math",
        consequence="arbitrary code execution",
        alternative="ast.literal_eval",
    ))
    session.add(MemoryValidation(
        memory_id=m.id, validated=True,
        evidence="caught in code review",
        validator_model="gpt-4o",
        created_at=now - timedelta(days=10),
    ))
    session.add(ProjectMemory(project_id=proj.id, memory_id=m.id))
    session.commit()
    return m


# ── engine: describe() ──


def test_describe_carries_body_and_lineage(session, org):
    m = _seed(session, org.id)
    payload = describe(session, m)

    assert payload["content"] == BODY
    assert payload["title"] == m.title
    assert payload["cite"] == f"[mem:{short_hash(m.id)}]"
    assert payload["maturity"] == "canon"
    assert payload["tags"] == ["python", "security", "eval"]
    assert payload["projects"] == ["PaymentsAPI"]
    assert payload["source_agent"] == "claude-code"
    assert payload["anti_pattern"]["severity"] == "critical"
    assert payload["anti_pattern"]["alternative"] == "ast.literal_eval"

    kinds = [e["kind"] for e in payload["lineage"]]
    assert "recorded" in kinds
    assert "validated" in kinds
    assert "promoted" in kinds


def test_describe_includes_decision_block(session, org):
    m = Memory(
        organization_id=org.id,
        type=MemoryType.DECISION.value,
        title="FastAPI over Flask for new async services",
        content="Native async, Pydantic validation, OpenAPI for free.",
        tags=["python", "api"],
        maturity=MaturityLevel.CANON.value,
        confidence_score=0.9,
    )
    session.add(m)
    session.flush()
    session.add(Decision(
        memory_id=m.id, chosen="FastAPI",
        alternatives=[{"name": "Flask", "reason_rejected": "no native async"}],
    ))
    session.commit()

    payload = describe(session, m)
    assert payload["decision"]["chosen"] == "FastAPI"
    assert payload["decision"]["alternatives"][0]["name"] == "Flask"


# ── CLI: memee show ──


def _cli_seed(runner, tmp_path, monkeypatch):
    _patch_db(tmp_path, monkeypatch)
    runner.invoke(cli, ["init"])

    from memee.storage.database import get_session, init_db
    from memee.storage.models import Organization

    session = get_session(init_db())
    org = session.query(Organization).first()
    m = _seed(session, org.id)
    ident = (m.id, short_hash(m.id))
    session.close()
    return ident


def test_show_cli_renders_full_body(tmp_path, monkeypatch):
    runner = CliRunner()
    full_id, short = _cli_seed(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["show", short])
    assert result.exit_code == 0, result.output

    # The whole body, not the briefing's 200-char excerpt.
    assert "ast.literal_eval" in result.output
    assert "attribute traversal to os.system" in result.output.replace("\n", " ")

    # Metadata + provenance.
    assert f"[mem:{short}]" in result.output
    assert "maturity=canon" in result.output
    assert "severity=critical" in result.output
    assert "python, security, eval" in result.output
    assert "PaymentsAPI" in result.output
    assert "claude-code" in result.output

    # Anti-pattern detail + lineage + source.
    assert "Consequence: arbitrary code execution" in result.output
    assert "Lineage:" in result.output
    assert "gpt-4o" in result.output
    assert "github.com/gizmax/memee/pull/47" in result.output


def test_show_cli_json_round_trips(tmp_path, monkeypatch):
    runner = CliRunner()
    full_id, short = _cli_seed(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["show", short, "--format", "json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["id"] == full_id
    assert payload["content"] == BODY
    assert payload["lineage"]


def test_show_cli_accepts_full_uuid_and_bracketed_token(tmp_path, monkeypatch):
    runner = CliRunner()
    full_id, short = _cli_seed(runner, tmp_path, monkeypatch)

    for ident in (full_id, full_id[:12], f"[mem:{short}]"):
        result = runner.invoke(cli, ["show", ident, "--format", "json"])
        assert result.exit_code == 0, f"{ident}: {result.output}"
        assert json.loads(result.output)["id"] == full_id


def test_show_cli_no_lineage_flag(tmp_path, monkeypatch):
    runner = CliRunner()
    full_id, short = _cli_seed(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["show", short, "--no-lineage"])
    assert result.exit_code == 0, result.output
    assert "Lineage:" not in result.output
    assert "ast.literal_eval" in result.output


def test_show_cli_unknown_hash_clean_error(tmp_path, monkeypatch):
    runner = CliRunner()
    _cli_seed(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["show", "deadbeef"])
    assert result.exit_code != 0
    err = result.output + (
        result.stderr_bytes.decode() if result.stderr_bytes else ""
    )
    assert "no unique memory matches" in err.lower()
    assert "traceback" not in err.lower()


# ── MCP: memory_get ──


def _call(tool, *args, **kwargs):
    fn = getattr(tool, "fn", None) or tool
    return json.loads(asyncio.run(fn(*args, **kwargs)))


def test_memory_get_returns_content_and_lineage(tmp_path, monkeypatch):
    runner = CliRunner()
    full_id, short = _cli_seed(runner, tmp_path, monkeypatch)

    import memee.mcp_server as ms
    monkeypatch.setattr(ms, "_cached_engine", None)
    monkeypatch.setattr(ms, "_cached_factory", None)

    payload = _call(ms.memory_get, short)
    assert payload["status"] == "ok"
    mem = payload["memory"]
    assert mem["id"] == full_id
    assert mem["content"] == BODY
    assert mem["maturity"] == "canon"
    assert mem["anti_pattern"]["severity"] == "critical"
    assert [e["kind"] for e in mem["lineage"]].count("validated") == 1


def test_memory_get_accepts_bracketed_handle(tmp_path, monkeypatch):
    runner = CliRunner()
    full_id, short = _cli_seed(runner, tmp_path, monkeypatch)

    import memee.mcp_server as ms
    monkeypatch.setattr(ms, "_cached_engine", None)
    monkeypatch.setattr(ms, "_cached_factory", None)

    payload = _call(ms.memory_get, f"[mem:{short}]")
    assert payload["status"] == "ok"
    assert payload["memory"]["id"] == full_id


def test_memory_get_unknown_id_is_readable(tmp_path, monkeypatch):
    runner = CliRunner()
    _cli_seed(runner, tmp_path, monkeypatch)

    import memee.mcp_server as ms
    monkeypatch.setattr(ms, "_cached_engine", None)
    monkeypatch.setattr(ms, "_cached_factory", None)

    payload = _call(ms.memory_get, "deadbeef")
    assert payload["status"] == "not_found"
    assert "memory_search" in payload["message"]

    empty = _call(ms.memory_get, "")
    assert empty["status"] == "not_found"


def test_memory_get_is_registered_as_a_tool():
    """The tool has to be reachable by name, not just importable."""
    import memee.mcp_server as ms

    tools = asyncio.run(ms.mcp.list_tools())
    names = {t.name for t in tools}
    assert "memory_get" in names
    tool = next(t for t in tools if t.name == "memory_get")
    # v2.4.19 rewrote every core description to open with "Call when …";
    # the citation-handle contract still has to be spelled out below it.
    description = tool.description or ""
    assert description.startswith("Call when a briefing bullet")
    assert "[mem:abc12345]" in description


# ── The round trip the plan actually asks for ──


def test_briefing_handle_resolves_through_memory_get(tmp_path, monkeypatch):
    """A handle lifted verbatim out of a briefing bullet must open."""
    import re

    runner = CliRunner()
    full_id, short = _cli_seed(runner, tmp_path, monkeypatch)

    from memee.engine.router import smart_briefing
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    brief = smart_briefing(session, task="parse user-supplied math safely")
    session.close()

    handles = re.findall(r"\[mem:([0-9a-f]{8})", brief)
    assert handles, f"briefing produced no handles:\n---\n{brief}\n---"

    import memee.mcp_server as ms
    monkeypatch.setattr(ms, "_cached_engine", None)
    monkeypatch.setattr(ms, "_cached_factory", None)

    for h in handles:
        payload = _call(ms.memory_get, h)
        assert payload["status"] == "ok", f"dangling handle {h}"
        assert payload["memory"]["content"]
