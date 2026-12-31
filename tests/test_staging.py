"""v2.4.21 (plan 4.4) — the staging pen.

A staged memory has been through the quality gate and then withheld.
The assertions here are all one shape: *this read surface does not see
it*. That list is the feature — the CLI verbs are just how a human
moves rows in and out of it.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from memee.storage.models import (
    AntiPattern,
    MaturityLevel,
    Memory,
    MemoryRevision,
    MemoryType,
)
from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED


def _memory(session, staged: bool = False, **kw) -> Memory:
    memory = Memory(
        type=kw.pop("type", MemoryType.PATTERN.value),
        title=kw.pop("title", "Always pool database connections"),
        content=kw.pop("content", "Open exactly one pool per process."),
        tags=kw.pop("tags", ["database", "performance"]),
        maturity=kw.pop("maturity", MaturityLevel.CANON.value),
        confidence_score=kw.pop("confidence_score", 0.9),
        status=STATUS_STAGED if staged else STATUS_ACTIVE,
        **kw,
    )
    session.add(memory)
    session.commit()
    return memory


# ── the column itself ──


def test_status_defaults_to_active(session):
    memory = _memory(session)
    assert memory.status == STATUS_ACTIVE


def test_predicate_fails_open_on_null(session):
    """The filter is "not staged", never "equals active".

    The column is NOT NULL today, so a NULL can only arrive from a
    hand-edited DB or a schema older than the migration. Those rows must
    stay *visible*: a bug that hides the knowledge base is far worse than
    one that shows a draft. Asserted on the compiled predicate because
    the constraint makes the state unreachable through the ORM.
    """
    from memee.storage.staging import active_clause

    sql = str(active_clause().compile(compile_kwargs={"literal_binds": True}))
    assert "IS NULL" in sql
    assert "staged" in sql


# ── read surfaces ──


def test_search_hides_staged(session):
    active = _memory(session, title="Pool database connections in production")
    staged = _memory(
        session, staged=True, title="Pool database connections with pgbouncer"
    )

    from memee.engine.search import search_memories

    ids = {r["memory"].id for r in search_memories(session, "pool connections")}
    assert active.id in ids
    assert staged.id not in ids


def test_search_include_staged_returns_it(session):
    staged = _memory(
        session, staged=True, title="Pool database connections with pgbouncer"
    )

    from memee.engine.search import search_memories

    ids = {
        r["memory"].id
        for r in search_memories(session, "pool connections", include_staged=True)
    }
    assert staged.id in ids


def test_fallback_search_hides_staged(session):
    """The LIKE fallback is a separate code path and leaks independently."""
    from memee.engine.search import _fallback_search

    staged = _memory(session, staged=True, title="Zzqx unique staged title")
    hits = _fallback_search(session, "Zzqx", None, None, None, 10)
    assert staged.id not in {r["memory"].id for r in hits}

    hits = _fallback_search(
        session, "Zzqx", None, None, None, 10, include_staged=True
    )
    assert staged.id in {r["memory"].id for r in hits}


def test_router_layer0_hides_staged_critical_antipattern(session):
    """Layer 0 bypasses every relevance check — the loudest place to leak."""
    from memee.engine.router import smart_briefing

    staged = _memory(
        session,
        staged=True,
        type=MemoryType.ANTI_PATTERN.value,
        title="Never ship staged secrets to production logs",
        maturity=MaturityLevel.CANON.value,
    )
    session.add(
        AntiPattern(
            memory_id=staged.id,
            severity="critical",
            trigger="logging",
            consequence="leak",
        )
    )
    session.commit()

    brief = smart_briefing(session, task="write logging code")
    assert "staged secrets" not in brief


def test_router_layer05_hides_staged_pinned(session):
    from memee.engine.router import smart_briefing

    _memory(
        session,
        staged=True,
        title="Company policy: staged pin must not surface",
        is_authoritative=True,
        tags=[],
    )
    brief = smart_briefing(session, task="anything at all")
    assert "staged pin must not surface" not in brief


def test_router_layer1_hides_staged(session):
    from memee.engine.router import smart_briefing

    _memory(session, staged=True, title="Retry with exponential backoff staged")
    brief = smart_briefing(session, task="retry with exponential backoff")
    assert "backoff staged" not in brief


def test_dream_promotion_skips_staged(session):
    """Staged rows must not climb the maturity ladder inside the pen."""
    from memee.engine.dream import _propose_promotions

    staged = _memory(
        session,
        staged=True,
        maturity=MaturityLevel.HYPOTHESIS.value,
        confidence_score=0.95,
        validation_count=20,
        project_count=9,
        application_count=15,
    )
    _propose_promotions(session)
    session.commit()

    assert session.get(Memory, staged.id).maturity == MaturityLevel.HYPOTHESIS.value


def test_propagation_skips_staged(session):
    from memee.engine.propagation import run_propagation_cycle

    _memory(session, staged=True, confidence_score=0.9)
    stats = run_propagation_cycle(session)
    assert stats["memories_checked"] == 0


def test_pack_export_skips_staged(session):
    from memee.engine.packs import _select_export_memories

    active = _memory(session)
    staged = _memory(session, staged=True, title="Staged canon should not ship")
    ids = {m.id for m in _select_export_memories(session, canon_only=False)}
    assert active.id in ids
    assert staged.id not in ids


def test_cmam_sync_skips_staged(session):
    from memee.adapters.cmam import iter_eligible_memories

    staged = _memory(session, staged=True)
    assert staged.id not in {m.id for m in iter_eligible_memories(session)}


def test_memory_tool_does_not_expose_staged(db_engine, session, tmp_path):
    from memee.adapters.memory_tool import MemeeMemoryTool

    _memory(session, staged=True, title="Staged draft not a file")
    tool = MemeeMemoryTool(
        db_url=str(tmp_path / "test.db"), notes_root=tmp_path / "notes"
    )
    listing = tool.view("/memories")
    assert "staged-draft-not-a-file" not in listing


# ── CLI ──


@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    from memee import config
    from memee.storage.database import get_engine, init_db

    db = tmp_path / "cli.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db))
    monkeypatch.setattr(config.settings, "db_path", db)
    init_db(get_engine(db))
    return db


def _run(args, **kw):
    from memee.cli import cli

    return CliRunner().invoke(cli, args, **kw)


def _session(db):
    from memee.storage.database import get_engine, get_session

    return get_session(get_engine(db))


def test_cli_record_stage_flag(cli_db):
    result = _run([
        "record", "pattern", "Prefer uv over pip for CI installs",
        "-c", "uv resolves and installs in one pass; CI wall time drops.",
        "-t", "python,ci", "--stage",
    ])
    assert result.exit_code == 0, result.output
    assert "[staged]" in result.output

    s = _session(cli_db)
    assert s.query(Memory).one().status == STATUS_STAGED


def test_cli_warn_and_decide_stage_flags(cli_db):
    r1 = _run([
        "warn", "Never disable TLS verification in tests",
        "--trigger", "flaky cert errors", "--consequence", "silent MITM",
        "--stage",
    ])
    assert r1.exit_code == 0, r1.output
    r2 = _run(["decide", "Postgres", "--over", "MySQL", "--stage"])
    assert r2.exit_code == 0, r2.output

    s = _session(cli_db)
    assert {m.status for m in s.query(Memory).all()} == {STATUS_STAGED}


def test_cli_stage_list_and_commit(cli_db):
    _run([
        "record", "pattern", "Prefer uv over pip for CI installs",
        "-c", "uv resolves and installs in one pass; CI wall time drops.",
        "-t", "python,ci", "--stage",
    ])
    listing = _run(["stage", "list"])
    assert listing.exit_code == 0, listing.output
    assert "Prefer uv over pip" in listing.output

    s = _session(cli_db)
    memory_id = s.query(Memory).one().id
    short = memory_id.replace("-", "")[:8]
    s.close()

    result = _run(["stage", "commit", short])
    assert result.exit_code == 0, result.output

    s = _session(cli_db)
    memory = s.get(Memory, memory_id)
    assert memory.status == STATUS_ACTIVE

    # ...and it is now findable.
    found = _run(["search", "uv pip CI installs"])
    assert "Prefer uv over pip" in found.output


def test_cli_stage_commit_writes_audit_and_revision(cli_db):
    _run([
        "record", "pattern", "Prefer uv over pip for CI installs",
        "-c", "uv resolves and installs in one pass; CI wall time drops.",
        "-t", "python,ci", "--stage",
    ])
    s = _session(cli_db)
    memory_id = s.query(Memory).one().id
    s.close()

    _run(["stage", "commit", "--all"])

    s = _session(cli_db)
    from memee.storage.models import AuditEvent

    actions = {e.action for e in s.query(AuditEvent).all()}
    assert "promote_staged" in actions

    kinds = [
        r.change_kind
        for r in s.query(MemoryRevision)
        .filter(MemoryRevision.memory_id == memory_id)
        .order_by(MemoryRevision.rev)
        .all()
    ]
    assert kinds == ["create", "stage_commit"]


def test_cli_stage_drop_removes_memory_and_revisions(cli_db):
    _run([
        "record", "pattern", "Prefer uv over pip for CI installs",
        "-c", "uv resolves and installs in one pass; CI wall time drops.",
        "-t", "python,ci", "--stage",
    ])
    s = _session(cli_db)
    memory_id = s.query(Memory).one().id
    short = memory_id.replace("-", "")[:8]
    assert s.query(MemoryRevision).count() == 1
    s.close()

    result = _run(["stage", "drop", short, "--yes"])
    assert result.exit_code == 0, result.output

    s = _session(cli_db)
    assert s.get(Memory, memory_id) is None
    assert s.query(MemoryRevision).count() == 0
    # The tombstone outlives the body.
    from memee.storage.models import AuditEvent

    assert (
        s.query(AuditEvent).filter(AuditEvent.action == "delete").count() == 1
    )


def test_cli_stage_drop_refuses_active_memory(cli_db):
    _run([
        "record", "pattern", "Prefer uv over pip for CI installs",
        "-c", "uv resolves and installs in one pass; CI wall time drops.",
        "-t", "python,ci",
    ])
    s = _session(cli_db)
    short = s.query(Memory).one().id.replace("-", "")[:8]
    s.close()

    result = _run(["stage", "drop", short, "--yes"])
    assert result.exit_code == 1
    assert "is active, not" in result.output


def test_cli_search_include_staged_marks_rows(cli_db):
    _run([
        "record", "pattern", "Prefer uv over pip for CI installs",
        "-c", "uv resolves and installs in one pass; CI wall time drops.",
        "-t", "python,ci", "--stage",
    ])
    hidden = _run(["search", "uv pip CI"])
    assert "Prefer uv over pip" not in hidden.output

    shown = _run(["search", "uv pip CI", "--include-staged"])
    assert "Prefer uv over pip" in shown.output
    assert "[staged]" in shown.output


# ── MCP ──


def test_mcp_memory_record_stage_parameter(session, monkeypatch):
    import asyncio

    import memee.mcp_server as mcp_server

    monkeypatch.setattr(mcp_server, "_get_session", lambda: session)

    payload = json.loads(
        asyncio.run(
            mcp_server.memory_record(
                type="pattern",
                title="Prefer uv over pip for CI installs",
                content=(
                    "uv resolves and installs in one pass, so CI wall time "
                    "drops and the lockfile stays authoritative."
                ),
                tags="python,ci",
                stage=True,
            )
        )
    )
    assert payload["status"] == "staged"
    assert session.get(Memory, payload["memory"]["id"]).status == STATUS_STAGED


def test_mcp_memory_record_defaults_to_active(session, monkeypatch):
    import asyncio

    import memee.mcp_server as mcp_server

    monkeypatch.setattr(mcp_server, "_get_session", lambda: session)

    payload = json.loads(
        asyncio.run(
            mcp_server.memory_record(
                type="pattern",
                title="Prefer uv over pip for CI installs",
                content=(
                    "uv resolves and installs in one pass, so CI wall time "
                    "drops and the lockfile stays authoritative."
                ),
                tags="python,ci",
            )
        )
    )
    assert payload["status"] == "recorded"
    assert session.get(Memory, payload["memory"]["id"]).status == STATUS_ACTIVE
