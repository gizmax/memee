"""v2.4.20 (plan 2.4) — ``memee forget``, with and without ``--purge``.

Deprecation is the normal ending: the row stays, the router stops
showing it, the evidence trail survives. ``--purge`` is the other thing
— a leaked secret, an erasure request — where the body itself must stop
existing everywhere, including the FTS index and the impact rows that
quote it. All that is left is one audit tombstone carrying the sha256.

Coverage:
  * without ``--purge``: deprecate, body kept, audit event written;
  * with ``--purge``: the memory, its tags, project links, validations,
    connections, impact rows and FTS entry are gone;
  * the tombstone survives the row it describes and is findable by hash;
  * confirmation is required, and ``--yes`` skips it;
  * an unknown or ambiguous hash produces a readable error.
"""

from __future__ import annotations

import csv
import io

from click.testing import CliRunner
from sqlalchemy import text

from memee.cli import cli
from memee.storage.audit import content_hash
from memee.storage.models import (
    AntiPattern,
    AuditEvent,
    MaturityLevel,
    Memory,
    MemoryConnection,
    MemoryTag,
    MemoryType,
    MemoryValidation,
    Project,
    ProjectMemory,
)


SECRET_BODY = (
    "The staging deploy key was pasted into the runbook: "
    "supersecrettoken-9f3a. Rotate it and never paste a credential into "
    "a memory again."
)


def _patch_db(tmp_path, monkeypatch):
    db_path = tmp_path / "forget.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    return db_path


def _seed(tmp_path, monkeypatch, runner):
    """A memory with every kind of dependent row hanging off it."""
    _patch_db(tmp_path, monkeypatch)
    runner.invoke(cli, ["init"])

    from memee.engine.impact import ImpactEvent
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Organization

    session = get_session(init_db())
    org = session.query(Organization).first()

    project = Project(
        organization_id=org.id, name="Runbooks", path=str(tmp_path / "runbooks"),
    )
    session.add(project)
    session.flush()

    memory = Memory(
        organization_id=org.id,
        type=MemoryType.ANTI_PATTERN.value,
        title="Deploy key pasted into the runbook",
        content=SECRET_BODY,
        tags=["security", "secrets"],
        maturity=MaturityLevel.TESTED.value,
    )
    other = Memory(
        organization_id=org.id,
        type=MemoryType.PATTERN.value,
        title="Rotate deploy keys on a schedule",
        content="Quarterly rotation, automated, with an owner per key.",
        tags=["security"],
    )
    session.add_all([memory, other])
    session.flush()

    session.add_all([
        AntiPattern(
            memory_id=memory.id, severity="critical",
            trigger="pasting a credential", consequence="key leaks",
            alternative="reference the secret store",
        ),
        MemoryTag(memory_id=memory.id, tag="security"),
        MemoryTag(memory_id=memory.id, tag="secrets"),
        ProjectMemory(project_id=project.id, memory_id=memory.id),
        MemoryValidation(memory_id=memory.id, validated=True, evidence="seen in review"),
        MemoryConnection(
            source_id=other.id, target_id=memory.id, relationship_type="related_to",
        ),
        ImpactEvent(
            memory_id=memory.id, impact_type="mistake_avoided",
            memory_shown=SECRET_BODY, agent="claude-code",
        ),
    ])
    session.commit()
    ident = (memory.id, other.id, project.id)
    session.close()
    return ident


def _fresh_session():
    from memee.storage.database import get_session, init_db

    return get_session(init_db())


def _fts_hits(session, term: str) -> int:
    return session.execute(
        text("SELECT count(*) FROM memories_fts WHERE memories_fts MATCH :q"),
        {"q": term},
    ).scalar()


# ── without --purge: deprecate ──


def test_forget_without_purge_deprecates_and_keeps_the_body(tmp_path, monkeypatch):
    runner = CliRunner()
    memory_id, _, _ = _seed(tmp_path, monkeypatch, runner)

    result = runner.invoke(cli, ["forget", memory_id[:8]])
    assert result.exit_code == 0, result.output
    assert "Deprecated" in result.output
    assert "--purge" in result.output

    session = _fresh_session()
    memory = session.get(Memory, memory_id)
    assert memory is not None
    assert memory.maturity == MaturityLevel.DEPRECATED.value
    assert memory.content == SECRET_BODY
    assert memory.deprecated_reason
    actions = {e.action for e in session.query(AuditEvent).all()}
    assert "deprecate" in actions
    assert "delete" not in actions
    session.close()


def test_forget_twice_without_purge_is_a_no_op(tmp_path, monkeypatch):
    runner = CliRunner()
    memory_id, _, _ = _seed(tmp_path, monkeypatch, runner)

    runner.invoke(cli, ["forget", memory_id[:8]])
    again = runner.invoke(cli, ["forget", memory_id[:8]])
    assert again.exit_code == 0
    assert "Already deprecated" in again.output


def test_forget_with_reason_records_it(tmp_path, monkeypatch):
    runner = CliRunner()
    memory_id, _, _ = _seed(tmp_path, monkeypatch, runner)

    runner.invoke(cli, ["forget", memory_id[:8], "--reason", "runbook rewritten"])
    session = _fresh_session()
    assert "runbook rewritten" in session.get(Memory, memory_id).deprecated_reason
    session.close()


# ── with --purge: hard delete ──


def test_purge_removes_the_memory_and_its_dependents(tmp_path, monkeypatch):
    runner = CliRunner()
    memory_id, other_id, project_id = _seed(tmp_path, monkeypatch, runner)

    session = _fresh_session()
    assert _fts_hits(session, "supersecrettoken") == 1
    session.close()

    result = runner.invoke(cli, ["forget", memory_id[:8], "--purge", "--yes"])
    assert result.exit_code == 0, result.output
    assert "Purged" in result.output

    from memee.engine.impact import ImpactEvent

    session = _fresh_session()
    assert session.get(Memory, memory_id) is None
    assert session.query(MemoryTag).filter_by(memory_id=memory_id).count() == 0
    assert session.query(ProjectMemory).filter_by(memory_id=memory_id).count() == 0
    assert session.query(MemoryValidation).filter_by(memory_id=memory_id).count() == 0
    assert session.query(AntiPattern).filter_by(memory_id=memory_id).count() == 0
    assert session.query(ImpactEvent).filter_by(memory_id=memory_id).count() == 0
    assert session.query(MemoryConnection).filter(
        (MemoryConnection.source_id == memory_id)
        | (MemoryConnection.target_id == memory_id)
    ).count() == 0

    # FTS row is gone, so the body is unsearchable.
    assert _fts_hits(session, "supersecrettoken") == 0

    # Bystanders survive.
    assert session.get(Memory, other_id) is not None
    assert session.get(Project, project_id) is not None
    session.close()


def test_purge_leaves_no_plaintext_residue_in_the_db_file(tmp_path, monkeypatch):
    """Erasure means the bytes are gone, not just the row. secure_delete=ON zeros
    freed pages, so the purged body is not recoverable with `strings` from the
    live .db file (the GDPR / leaked-secret invariant)."""
    import shutil
    import subprocess

    strings_bin = shutil.which("strings")
    if not strings_bin:
        import pytest as _pytest
        _pytest.skip("strings(1) not available")

    runner = CliRunner()
    memory_id, _, _ = _seed(tmp_path, monkeypatch, runner)
    db_path = tmp_path / "forget.db"

    # Fold the WAL into the main file so the body sits in a real db page, then
    # sanity-check the secret IS there (otherwise the test proves nothing).
    session = _fresh_session()
    session.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
    session.close()
    pre = subprocess.run([strings_bin, str(db_path)], capture_output=True, text=True).stdout
    assert "supersecrettoken" in pre, "sentinel not in DB before purge — bad setup"

    result = runner.invoke(cli, ["forget", memory_id[:8], "--purge", "--yes"])
    assert result.exit_code == 0, result.output

    # Fold the WAL back again so the check sees the settled (zeroed) bytes.
    session = _fresh_session()
    session.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
    session.close()

    post = subprocess.run([strings_bin, str(db_path)], capture_output=True, text=True).stdout
    assert "supersecrettoken" not in post, "purged body still recoverable from freed pages"


def test_purge_leaves_a_tombstone_with_the_hash(tmp_path, monkeypatch):
    runner = CliRunner()
    memory_id, _, _ = _seed(tmp_path, monkeypatch, runner)

    runner.invoke(cli, ["forget", memory_id[:8], "--purge", "--yes"])

    session = _fresh_session()
    tombstone = session.query(AuditEvent).filter_by(action="delete").one()
    assert tombstone.memory_id == memory_id
    assert tombstone.before_hash == content_hash(SECRET_BODY)
    assert tombstone.after_hash is None
    # The tombstone proves what was there without keeping it.
    assert "supersecrettoken" not in (tombstone.before_hash or "")
    session.close()


def test_tombstone_is_findable_by_hash_after_the_row_is_gone(tmp_path, monkeypatch):
    runner = CliRunner()
    memory_id, _, _ = _seed(tmp_path, monkeypatch, runner)
    runner.invoke(cli, ["forget", memory_id[:8], "--purge", "--yes"])

    # `memee audit --memory <hash>` cannot resolve a purged memory the
    # normal way — it must still find the tombstone by raw id prefix.
    result = runner.invoke(cli, ["audit", "--memory", memory_id[:8], "--csv"])
    assert result.exit_code == 0, result.output
    rows = list(csv.DictReader(io.StringIO(result.output)))
    assert [r["action"] for r in rows] == ["delete"]
    assert rows[0]["before_hash"] == content_hash(SECRET_BODY)


def test_purge_asks_before_deleting(tmp_path, monkeypatch):
    runner = CliRunner()
    memory_id, _, _ = _seed(tmp_path, monkeypatch, runner)

    declined = runner.invoke(cli, ["forget", memory_id[:8], "--purge"], input="n\n")
    assert declined.exit_code == 0, declined.output
    assert "Aborted" in declined.output

    session = _fresh_session()
    assert session.get(Memory, memory_id) is not None
    assert session.query(AuditEvent).filter_by(action="delete").count() == 0
    session.close()

    confirmed = runner.invoke(cli, ["forget", memory_id[:8], "--purge"], input="y\n")
    assert confirmed.exit_code == 0, confirmed.output
    session = _fresh_session()
    assert session.get(Memory, memory_id) is None
    session.close()


def test_purge_survives_search_telemetry_pointing_at_the_memory(tmp_path, monkeypatch):
    """SearchEvent has no FK — its references are nulled, not orphaned."""
    runner = CliRunner()
    memory_id, _, _ = _seed(tmp_path, monkeypatch, runner)

    from memee.storage.models import SearchEvent

    session = _fresh_session()
    session.add(SearchEvent(
        query_text="deploy key", returned_count=1,
        top_memory_id=memory_id, accepted_memory_id=memory_id,
        position_of_accepted=0,
    ))
    session.commit()
    session.close()

    result = runner.invoke(cli, ["forget", memory_id[:8], "--purge", "--yes"])
    assert result.exit_code == 0, result.output

    session = _fresh_session()
    event = session.query(SearchEvent).one()
    assert event.top_memory_id is None
    assert event.accepted_memory_id is None
    assert event.position_of_accepted is None
    session.close()


# ── errors ──


def test_unknown_hash_is_a_readable_error(tmp_path, monkeypatch):
    runner = CliRunner()
    _seed(tmp_path, monkeypatch, runner)

    result = runner.invoke(cli, ["forget", "deadbeef", "--purge", "--yes"])
    assert result.exit_code == 1
    assert "no unique memory" in result.output
    assert "memee search" in result.output
    assert "Traceback" not in result.output


def test_unknown_hash_without_purge_is_also_readable(tmp_path, monkeypatch):
    runner = CliRunner()
    _seed(tmp_path, monkeypatch, runner)

    result = runner.invoke(cli, ["forget", "deadbeef"])
    assert result.exit_code == 1
    assert "no unique memory" in result.output
