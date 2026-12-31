"""Wave 5.2 robustness: bootstrap ALTERs survive a held write lock.

The pre-fix bootstraps ran each ALTER on a bare connection and swallowed
*any* OperationalError — including ``database is locked`` — as if the column
had landed. Under a live server holding the WAL write lock that silently
produced a half-migrated DB (the real ``has_conflict`` incident). The fix
routes bootstrap DDL through ``_exec_ddl_with_retry``, which retries a
transient lock to the shared write deadline instead of dropping it.

These tests hold the write lock from a second connection for longer than a
single ``busy_timeout`` window, then assert the ALTER still lands — which it
only can if the statement is retried rather than skipped.
"""

from __future__ import annotations

import sqlite3
import threading
import time

from sqlalchemy import text

from memee.storage import concurrency
from memee.storage.database import _exec_ddl_with_retry, get_engine, init_db


def _column_exists(engine, table: str, col: str) -> bool:
    with engine.connect() as conn:
        cols = {c[1] for c in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()}
    return col in cols


def test_alter_lands_despite_held_write_lock(tmp_path, monkeypatch):
    # Short SQLite busy_timeout so the first ALTER attempt returns "locked"
    # well before the holder releases — forcing the Python-side retry to be
    # what actually completes the DDL.
    monkeypatch.setattr(concurrency, "BUSY_TIMEOUT_MS", 100)
    concurrency.reset_retry_stats()

    db = tmp_path / "lock.db"
    engine = init_db(get_engine(db))

    # Seed a row so the holder's UPDATE has something to lock.
    from memee.storage.database import get_session
    from memee.storage.models import Memory

    s = get_session(engine)
    s.add(Memory(id="m1", type="pattern", title="t title", content="c content"))
    s.commit()
    s.close()

    hold_started = threading.Event()
    release_at = time.monotonic() + 0.35

    def _holder() -> None:
        raw = sqlite3.connect(str(db), timeout=5.0)
        try:
            raw.execute("PRAGMA busy_timeout=5000")
            raw.execute("BEGIN IMMEDIATE")
            raw.execute("UPDATE memories SET title = 'held' WHERE id = 'm1'")
            hold_started.set()
            # Hold the write lock past the ALTER's first busy_timeout window.
            remaining = release_at - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            raw.commit()
        finally:
            raw.close()

    t = threading.Thread(target=_holder)
    t.start()
    assert hold_started.wait(2.0)

    # This must retry through the lock and succeed, not silently no-op.
    _exec_ddl_with_retry(
        engine, "ALTER TABLE memories ADD COLUMN lock_probe_col TEXT"
    )
    t.join(3.0)

    assert _column_exists(engine, "memories", "lock_probe_col")
    # At least one retry had to happen for the ALTER to get through.
    assert concurrency.retry_stats()["retries"] >= 1


def test_duplicate_column_is_benign(tmp_path):
    """Adding the same column twice is a no-op, not an error."""
    db = tmp_path / "dup.db"
    engine = init_db(get_engine(db))
    _exec_ddl_with_retry(engine, "ALTER TABLE memories ADD COLUMN dup_col TEXT")
    # Second time: SQLite raises "duplicate column name"; helper swallows it.
    _exec_ddl_with_retry(engine, "ALTER TABLE memories ADD COLUMN dup_col TEXT")
    assert _column_exists(engine, "memories", "dup_col")


def test_create_all_tolerates_lost_create_race(tmp_path, monkeypatch):
    """Concurrent first-run: create_all(checkfirst=True) is not atomic across
    processes, so the loser hit 'table ... already exists'. _create_all_with_retry
    must re-run and converge, not propagate the crash (loop iter 4, agent K)."""
    from sqlalchemy.exc import OperationalError

    from memee.storage.database import Base, _create_all_with_retry

    engine = get_engine(tmp_path / "race.db")

    calls = {"n": 0}
    real_create_all = Base.metadata.create_all

    def flaky_create_all(bind=None, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            # Simulate a peer process winning the CREATE between our checkfirst
            # and our CREATE TABLE.
            raise OperationalError("CREATE TABLE brains", {}, Exception("table brains already exists"))
        return real_create_all(bind if bind is not None else engine, *args, **kwargs)

    monkeypatch.setattr(Base.metadata, "create_all", flaky_create_all)

    # Must not raise, and must actually build the schema on the retry.
    _create_all_with_retry(engine)
    assert calls["n"] >= 2
    assert _column_exists(engine, "memories", "realm")
