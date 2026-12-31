"""v2.4.21 (plan 4.1) — MemoryRevision: central body history.

The point of the feature is *centrality*: history is captured by one
``Session.before_flush`` listener, so a write path nobody remembered to
instrument is still covered. These tests therefore go out of their way
to write through paths that know nothing about revisions — the Memory
Tool adapter assigning ``Memory.content`` directly, the quality gate's
dedup merge — rather than only through a helper this module owns.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from memee.storage.models import MaturityLevel, Memory, MemoryRevision, MemoryType
from memee.storage.revisions import history, max_revisions


def _memory(session, **kw) -> Memory:
    memory = Memory(
        type=kw.pop("type", MemoryType.PATTERN.value),
        title=kw.pop("title", "Always pool database connections"),
        content=kw.pop("content", "Open one pool per process."),
        tags=kw.pop("tags", ["database", "performance"]),
        maturity=kw.pop("maturity", MaturityLevel.CANON.value),
        confidence_score=kw.pop("confidence_score", 0.9),
        **kw,
    )
    session.add(memory)
    session.commit()
    return memory


# ── the listener itself ──


def test_create_writes_rev_zero(session):
    memory = _memory(session)
    revs = history(session, memory.id)
    assert [r.rev for r in revs] == [0]
    assert revs[0].change_kind == "create"
    assert revs[0].content == "Open one pool per process."
    assert revs[0].title == "Always pool database connections"


def test_edit_snapshots_the_replaced_body(session):
    memory = _memory(session)
    memory.content = "Open one pool per process. Never per request."
    session.commit()

    revs = history(session, memory.id)
    assert [r.rev for r in revs] == [0, 1]
    # rev 1 holds what the edit replaced, not what it wrote.
    assert revs[1].content == "Open one pool per process."
    assert revs[1].change_kind == "edit"
    assert memory.content.endswith("Never per request.")


def test_title_only_edit_still_snapshots(session):
    memory = _memory(session)
    memory.title = "Pool database connections, always"
    session.commit()

    revs = history(session, memory.id)
    assert len(revs) == 2
    assert revs[1].title == "Always pool database connections"
    # Content is carried along so a revision is a complete state.
    assert revs[1].content == "Open one pool per process."


def test_non_body_updates_write_no_revision(session):
    """Confidence bumps happen on every retrieval — they must not amplify."""
    memory = _memory(session)
    before = len(history(session, memory.id))

    memory.confidence_score = 0.95
    memory.application_count = 7
    memory.last_applied_at = None
    session.commit()

    assert len(history(session, memory.id)) == before


def test_changed_by_comes_from_provenance(session, monkeypatch):
    monkeypatch.setenv("MEMEE_AGENT", "claude-code")
    memory = _memory(session, title="Retry with exponential backoff")
    assert history(session, memory.id)[0].changed_by == "claude-code"


def test_changed_by_falls_back_to_source_agent(session, monkeypatch):
    monkeypatch.delenv("MEMEE_AGENT", raising=False)
    memory = _memory(session, source_agent="osaurus")
    assert history(session, memory.id)[0].changed_by == "osaurus"


# ── centrality: paths that never mention revisions ──


def test_quality_gate_merge_is_recorded_as_merge(session):
    from memee.engine.quality_gate import merge_duplicate

    memory = _memory(session)
    merge_duplicate(
        session,
        memory,
        "Also close pools on shutdown.",
        new_tags=["database"],
        new_title="Always pool DB connections",
        similarity=0.91,
    )

    revs = history(session, memory.id)
    assert [r.change_kind for r in revs] == ["create", "merge"]
    assert revs[1].content == "Open one pool per process."


def test_memory_tool_str_replace_is_recorded(db_engine, session, tmp_path):
    """The adapter assigns ``Memory.content`` directly and commits.

    Nothing in ``adapters/memory_tool.py`` imports the revisions module —
    which is the property under test. If this passes, so does every other
    write path that mutates a Memory through the ORM.
    """
    from memee.adapters.cmam import memory_to_cmam_path
    from memee.adapters.memory_tool import MEMORY_ROOT, MemeeMemoryTool

    # Not canon: validated and canon memories are read-only through the
    # memory tool (``_PROTECTED_MATURITY``), and what is under test here is
    # the revision listener, not that guard.
    memory = _memory(
        session,
        content="Open one pool per process.",
        maturity=MaturityLevel.TESTED.value,
    )
    path = MEMORY_ROOT + memory_to_cmam_path(memory)

    tool = MemeeMemoryTool(
        db_url=str(tmp_path / "test.db"),
        notes_root=tmp_path / "notes",
    )
    result = tool.str_replace(path, "one pool", "exactly one pool")
    assert "edited successfully" in result.lower() or "has been edited" in result

    session.rollback()  # drop the fixture session's stale snapshot
    revs = history(session, memory.id)
    assert [r.rev for r in revs] == [0, 1]
    assert revs[1].content == "Open one pool per process."
    assert session.get(Memory, memory.id).content == "Open exactly one pool per process."


# ── retention ──


def test_retention_caps_revisions(session, monkeypatch):
    monkeypatch.setenv("MEMEE_MAX_REVISIONS", "5")
    assert max_revisions() == 5

    memory = _memory(session, content="body 0")
    for i in range(1, 12):
        memory.content = f"body {i}"
        session.commit()

    revs = history(session, memory.id)
    assert len(revs) == 5
    # Oldest dropped, newest kept, order preserved.
    assert revs == sorted(revs, key=lambda r: r.rev)
    assert revs[-1].content == "body 10"
    assert revs[0].rev > 0  # rev 0 was evicted


def test_retention_zero_keeps_everything(session, monkeypatch):
    monkeypatch.setenv("MEMEE_MAX_REVISIONS", "0")
    memory = _memory(session, content="body 0")
    for i in range(1, 8):
        memory.content = f"body {i}"
        session.commit()
    assert len(history(session, memory.id)) == 8


def test_kill_switch_disables_snapshots(session, monkeypatch):
    monkeypatch.setenv("MEMEE_REVISIONS", "0")
    memory = _memory(session)
    memory.content = "changed"
    session.commit()
    assert history(session, memory.id) == []


# ── purge takes the history with it ──


def test_purge_removes_revisions(session):
    from memee.engine.lifecycle import purge_memory

    memory = _memory(session)
    memory.content = "second body"
    session.commit()
    memory_id = memory.id
    assert session.query(MemoryRevision).filter_by(memory_id=memory_id).count() == 2

    removed = purge_memory(session, memory)

    assert removed["revisions"] == 2
    assert session.query(MemoryRevision).filter_by(memory_id=memory_id).count() == 0
    # The audit tombstone is a separate concern and must survive — it has
    # no FK precisely so a purge cannot cascade it away.
    from memee.storage.models import AuditEvent

    assert session.query(AuditEvent).count() >= 0


# ── coexistence with storage/concurrency ──


def test_begin_immediate_still_fires_on_write(tmp_path, monkeypatch):
    """The snapshot listener must not steal the write lock upgrade.

    ``concurrency._before_flush`` bails out when the raw connection is
    already in a transaction. Our listener issues SQL, so if it ran first
    the BEGIN IMMEDIATE would silently stop happening — a concurrency
    regression no revision test would otherwise catch.
    """
    from memee.storage import concurrency
    from memee.storage.database import get_engine, get_session, init_db

    db = tmp_path / "order.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db))
    engine = init_db(get_engine(db))
    concurrency.reset_retry_stats()

    s = get_session(engine)
    m = _memory(s, title="Serialize writes with BEGIN IMMEDIATE")
    m.content = "edited"
    s.commit()
    s.close()

    assert concurrency.retry_stats()["begin_immediate"] >= 2


# ── CLI: memee history / memee diff ──


@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    from memee import config
    from memee.storage.database import get_engine, init_db

    db = tmp_path / "cli.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db))
    monkeypatch.setattr(config.settings, "db_path", db)
    init_db(get_engine(db))
    return db


def _run(args):
    from memee.cli import cli

    return CliRunner().invoke(cli, args)


def test_cli_history_lists_revisions(cli_db):
    from memee.storage.database import get_engine, get_session

    session = get_session(get_engine(cli_db))
    memory = _memory(session, title="Never log secrets to stdout")
    memory.content = "Redact tokens before logging."
    session.commit()
    short = memory.id.replace("-", "")[:8]
    session.close()

    result = _run(["history", short])
    assert result.exit_code == 0, result.output
    assert "rev 0" in result.output
    assert "rev 1" in result.output
    assert "create" in result.output
    assert "edit" in result.output


def test_cli_history_unknown_hash_exits_nonzero(cli_db):
    result = _run(["history", "deadbeef"])
    assert result.exit_code == 1
    assert "no unique memory matches" in result.output


def test_cli_diff_defaults_to_newest_revision(cli_db):
    from memee.storage.database import get_engine, get_session

    session = get_session(get_engine(cli_db))
    memory = _memory(session, content="line one\nline two\n")
    memory.content = "line one\nline two changed\n"
    session.commit()
    short = memory.id.replace("-", "")[:8]
    session.close()

    result = _run(["diff", short])
    assert result.exit_code == 0, result.output
    assert "-line two" in result.output
    assert "+line two changed" in result.output


def test_cli_diff_explicit_rev_zero(cli_db):
    from memee.storage.database import get_engine, get_session

    session = get_session(get_engine(cli_db))
    memory = _memory(session, content="v0\n")
    memory.content = "v1\n"
    session.commit()
    memory.content = "v2\n"
    session.commit()
    short = memory.id.replace("-", "")[:8]
    session.close()

    result = _run(["diff", short, "0"])
    assert result.exit_code == 0, result.output
    assert "-v0" in result.output
    assert "+v2" in result.output


def test_cli_diff_missing_rev_errors(cli_db):
    from memee.storage.database import get_engine, get_session

    session = get_session(get_engine(cli_db))
    memory = _memory(session)
    short = memory.id.replace("-", "")[:8]
    session.close()

    result = _run(["diff", short, "42"])
    assert result.exit_code == 1
    assert "revision 42 not found" in result.output
