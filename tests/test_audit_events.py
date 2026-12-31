"""v2.4.20 (plan 2.3) — the audit trail.

Confidence history says how sure Memee is about a memory. ``AuditEvent``
says who acted on it — recorded, validated, invalidated, promoted,
deprecated, purged — which is the question a compliance review asks
first and the one Memee could not answer before this.

Coverage:
  * events appear on the instrumented write paths (CLI record + validate,
    MCP record + validate + invalidate, aging deprecation, purge);
  * ``after_hash`` is the sha256 of the body, ``before_hash`` only when
    content was destroyed — and no event stores the body itself;
  * provenance lands in ``actor_agent`` / ``actor_session``;
  * ``memee audit`` renders a table and ``--csv`` a parseable CSV, with
    ``--since`` / ``--memory`` / ``--action`` filters;
  * a logging failure never breaks the write it was describing.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone

from click.testing import CliRunner

from memee.cli import cli
from memee.storage.audit import (
    ACTION_DEPRECATE,
    ACTION_RECORD,
    content_hash,
    log_event,
)
from memee.storage.models import AuditEvent, MaturityLevel, Memory, MemoryType


BODY = (
    "Connection pooling: open the pool once per process, not per request. "
    "Why: TCP + TLS handshake dominates a short query. When: any service "
    "with more than a handful of DB round-trips per request."
)


def _run(coro):
    return asyncio.run(coro)


def _inject_session(monkeypatch, session):
    import memee.mcp_server as mod

    monkeypatch.setattr(mod, "_get_session", lambda: session)


def _actions(session) -> list[str]:
    return [
        e.action
        for e in session.query(AuditEvent).order_by(AuditEvent.ts.asc()).all()
    ]


# ── hashing ──


def test_content_hash_is_plain_sha256():
    assert content_hash(BODY) == hashlib.sha256(BODY.encode()).hexdigest()
    assert content_hash("") is None
    assert content_hash(None) is None


def test_record_event_carries_after_hash_only(session):
    memory = Memory(type=MemoryType.PATTERN.value, title="Pool connections", content=BODY)
    session.add(memory)
    session.flush()

    log_event(session, ACTION_RECORD, memory, commit=True)

    event = session.query(AuditEvent).one()
    assert event.action == ACTION_RECORD
    assert event.memory_id == memory.id
    assert event.after_hash == content_hash(BODY)
    assert event.before_hash is None


def test_no_event_ever_stores_the_body(session):
    memory = Memory(type=MemoryType.PATTERN.value, title="Pool connections", content=BODY)
    session.add(memory)
    session.flush()
    log_event(session, ACTION_RECORD, memory, commit=True)

    event = session.query(AuditEvent).one()
    for value in vars(event).values():
        if isinstance(value, str):
            assert "handshake dominates" not in value


def test_log_event_never_raises(session):
    """Auditing is metadata — a bad call must not take the write with it."""
    # A non-Memory object has no .id/.content: swallowed, not raised.
    log_event(session, ACTION_RECORD, object())
    # An over-long action is truncated to the column width, not rejected.
    event = log_event(session, "x" * 200, commit=True)
    assert event is not None
    assert len(event.action) == 40


# ── provenance ──


def test_actor_falls_back_through_env_then_row(session, monkeypatch):
    monkeypatch.setenv("MEMEE_AGENT", "fleet-worker-3")
    monkeypatch.setenv("MEMEE_SESSION", "sess-42")

    memory = Memory(
        type=MemoryType.PATTERN.value, title="Pool connections", content=BODY,
        source_agent="ignored-because-env-wins",
    )
    session.add(memory)
    session.flush()
    log_event(session, ACTION_RECORD, memory, commit=True)

    event = session.query(AuditEvent).one()
    assert event.actor_agent == "fleet-worker-3"
    assert event.actor_session == "sess-42"


def test_actor_uses_the_row_when_env_is_silent(session, monkeypatch):
    monkeypatch.delenv("MEMEE_AGENT", raising=False)
    monkeypatch.delenv("MEMEE_SESSION", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)

    memory = Memory(
        type=MemoryType.PATTERN.value, title="Pool connections", content=BODY,
        source_agent="claude-code", source_session="conv-9",
    )
    session.add(memory)
    session.flush()
    log_event(session, ACTION_RECORD, memory, commit=True)

    event = session.query(AuditEvent).one()
    assert event.actor_agent == "claude-code"
    assert event.actor_session == "conv-9"


# ── instrumented write paths ──


def test_mcp_memory_record_writes_an_audit_event(session, monkeypatch):
    from memee.mcp_server import memory_record

    _inject_session(monkeypatch, session)
    payload = json.loads(_run(memory_record(
        type="pattern",
        title="Open the connection pool once per process",
        content=BODY,
        tags="python,database",
    )))
    assert payload["status"] == "recorded"

    event = session.query(AuditEvent).filter_by(action=ACTION_RECORD).one()
    assert event.memory_id == payload["memory"]["id"]
    assert event.after_hash == content_hash(BODY)


def test_mcp_validate_and_invalidate_are_audited(session, monkeypatch):
    import importlib

    import memee.mcp_server as ms

    monkeypatch.setenv(ms.ADMIN_ENV, "1")
    module = importlib.reload(ms)
    try:
        monkeypatch.setattr(module, "_get_session", lambda: session)

        memory = Memory(
            type=MemoryType.PATTERN.value,
            title="Open the connection pool once per process",
            content=BODY,
        )
        session.add(memory)
        session.commit()

        _run(module.memory_validate(memory_id=memory.id, evidence="held in prod"))
        _run(module.memory_invalidate(memory_id=memory.id, reason="not on serverless"))

        assert "validate" in _actions(session)
        assert "invalidate" in _actions(session)
    finally:
        monkeypatch.undo()
        importlib.reload(ms)


def test_aging_deprecation_is_audited(session):
    from memee.engine.lifecycle import run_aging_cycle

    stale = Memory(
        type=MemoryType.PATTERN.value,
        title="Long-forgotten pattern nobody ever applied",
        content=BODY,
        created_at=datetime.now(timezone.utc) - timedelta(days=200),
        maturity=MaturityLevel.HYPOTHESIS.value,
    )
    session.add(stale)
    session.commit()

    stats = run_aging_cycle(session)
    assert stats["expired"] + stats["deprecated"] >= 1

    events = (
        session.query(AuditEvent).filter_by(action=ACTION_DEPRECATE).all()
    )
    assert [e.memory_id for e in events] == [stale.id]
    assert events[0].after_hash == content_hash(BODY)


def test_context_write_and_resolve_are_audited(session):
    """Context events carry no memory_id — there is no memory."""
    from memee.engine.context_store import mark_resolved, write_context

    blob = write_context(session, "TODO: finish the migration", "half done")
    mark_resolved(session, blob)

    events = session.query(AuditEvent).order_by(AuditEvent.ts.asc()).all()
    assert [e.action for e in events] == ["context_write", "context_resolve"]
    assert all(e.memory_id is None for e in events)
    assert all(e.before_hash is None and e.after_hash is None for e in events)


def test_manual_deprecate_is_audited(session):
    from memee.engine.lifecycle import deprecate_memory

    memory = Memory(
        type=MemoryType.PATTERN.value, title="Pool connections", content=BODY
    )
    session.add(memory)
    session.commit()

    deprecate_memory(session, memory, "superseded by the async driver")
    assert _actions(session) == [ACTION_DEPRECATE]


def test_dedup_merge_is_audited_as_an_edit(session):
    """A dedup-merge rewrites an existing memory's body — a real edit that
    `memee audit` must show, not a silent write. Carries before+after hash."""
    from memee.engine.quality_gate import merge_duplicate
    from memee.storage.audit import ACTION_EDIT

    memory = Memory(
        type=MemoryType.PATTERN.value, title="Timeout on outbound HTTP calls",
        content="Always set a timeout on outbound HTTP calls.",
    )
    session.add(memory)
    session.commit()
    before = content_hash(memory.content)

    merge_duplicate(
        session, memory,
        "Configure a connect timeout separately from the read timeout.",
        new_title="Connect timeout",
    )

    edits = (
        session.query(AuditEvent)
        .filter(AuditEvent.action == ACTION_EDIT, AuditEvent.memory_id == memory.id)
        .all()
    )
    assert len(edits) == 1, "the body rewrite must produce exactly one edit event"
    assert edits[0].before_hash == before
    assert edits[0].after_hash == content_hash(memory.content)
    assert edits[0].before_hash != edits[0].after_hash


# ── memee audit ──


def _patch_db(tmp_path, monkeypatch):
    db_path = tmp_path / "audit.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    return db_path


def _cli_record(runner, tmp_path, monkeypatch):
    _patch_db(tmp_path, monkeypatch)
    runner.invoke(cli, ["init"])
    result = runner.invoke(cli, [
        "record", "pattern", "Open the connection pool once per process",
        "-c", BODY, "-t", "python,database",
    ])
    assert result.exit_code == 0, result.output

    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    memory = session.query(Memory).one()
    ident = (memory.id, memory.content)
    session.close()
    return ident


def test_cli_record_then_audit_table(tmp_path, monkeypatch):
    runner = CliRunner()
    memory_id, body = _cli_record(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["audit"])
    assert result.exit_code == 0, result.output
    assert "record" in result.output
    assert memory_id[:8] in result.output
    assert content_hash(body)[:12] in result.output


def test_cli_validate_is_audited_too(tmp_path, monkeypatch):
    runner = CliRunner()
    memory_id, _ = _cli_record(runner, tmp_path, monkeypatch)

    assert runner.invoke(cli, ["validate", memory_id[:8]]).exit_code == 0

    result = runner.invoke(cli, ["audit"])
    assert "validate" in result.output
    assert "record" in result.output


def test_audit_csv_is_parseable(tmp_path, monkeypatch):
    runner = CliRunner()
    memory_id, body = _cli_record(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["audit", "--csv"])
    assert result.exit_code == 0, result.output

    rows = list(csv.DictReader(io.StringIO(result.output)))
    assert rows, result.output
    assert set(rows[0]) == {
        "ts", "action", "actor_agent", "actor_session", "client",
        "memory_id", "before_hash", "after_hash",
    }
    row = rows[0]
    assert row["action"] == ACTION_RECORD
    assert row["memory_id"] == memory_id
    assert row["after_hash"] == content_hash(body)
    # Timestamps round-trip as ISO.
    datetime.fromisoformat(row["ts"])


def test_audit_filters(tmp_path, monkeypatch):
    runner = CliRunner()
    memory_id, _ = _cli_record(runner, tmp_path, monkeypatch)
    runner.invoke(cli, ["validate", memory_id[:8]])

    only_record = runner.invoke(cli, ["audit", "--action", "record", "--csv"])
    rows = list(csv.DictReader(io.StringIO(only_record.output)))
    assert {r["action"] for r in rows} == {"record"}

    by_memory = runner.invoke(cli, ["audit", "--memory", memory_id[:8], "--csv"])
    rows = list(csv.DictReader(io.StringIO(by_memory.output)))
    assert rows and {r["memory_id"] for r in rows} == {memory_id}

    recent = runner.invoke(cli, ["audit", "--since", "1h", "--csv"])
    assert len(list(csv.DictReader(io.StringIO(recent.output)))) >= 2

    ancient = runner.invoke(cli, ["audit", "--since", "2000-01-01", "--csv"])
    assert len(list(csv.DictReader(io.StringIO(ancient.output)))) >= 2


def test_audit_since_rejects_nonsense(tmp_path, monkeypatch):
    runner = CliRunner()
    _cli_record(runner, tmp_path, monkeypatch)

    result = runner.invoke(cli, ["audit", "--since", "last tuesday"])
    assert result.exit_code != 0
    assert "--since" in result.output
    assert "Traceback" not in result.output


def test_audit_empty_says_so(tmp_path, monkeypatch):
    runner = CliRunner()
    _patch_db(tmp_path, monkeypatch)
    runner.invoke(cli, ["init"])

    result = runner.invoke(cli, ["audit"])
    assert result.exit_code == 0
    assert "No audit events" in result.output
