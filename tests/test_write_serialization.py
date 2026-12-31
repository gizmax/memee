"""Write serialization for concurrent clients over one SQLite file.

Covers the three guarantees ``memee.storage.concurrency`` is supposed to
provide once several MCP clients (Claude Code, mobile connector, Osaurus,
tailnet workers) share ``~/.memee/memee.db``:

  * concurrent writers finish without ``database is locked``,
  * a writer that finds the lock held backs off and retries instead of
    raising,
  * readers are never queued behind a writer (WAL is not thrown away by
    an over-eager ``BEGIN IMMEDIATE``).
"""

import sqlite3
import threading
import time

import pytest
from sqlalchemy import event

from memee.storage import concurrency
from memee.storage.database import get_engine, get_session, init_db
from memee.storage.models import Memory


def _raw_insert(conn: sqlite3.Connection, row_id: str, title: str) -> None:
    """Insert a memory through a plain sqlite3 connection.

    Used by the tests that impersonate a second client; every NOT NULL
    column has to be spelled out because the ORM-side defaults are
    client-side, not DDL defaults.
    """
    conn.execute(
        "INSERT INTO memories "
        "(id, type, maturity, title, content, is_authoritative, alpha, beta, half_life) "
        "VALUES (?, 'pattern', 'hypothesis', ?, 'body of a rival client', 0, 1.0, 1.0, 14.0)",
        (row_id, title),
    )


def _memory(title: str) -> Memory:
    return Memory(
        type="pattern",
        title=title,
        content=f"content for {title} — long enough to be a real memory",
        tags=["concurrency"],
    )


@pytest.fixture
def db_path(tmp_path):
    """A freshly initialised DB file, schema and triggers included."""
    path = tmp_path / "concurrent.db"
    engine = init_db(get_engine(path))
    engine.dispose()
    return path


@pytest.fixture(autouse=True)
def _clean_stats():
    concurrency.reset_retry_stats()
    yield
    concurrency.reset_retry_stats()


def _captured_statements(engine, sink):
    @event.listens_for(engine, "before_cursor_execute")
    def _capture(conn, cursor, statement, params, ctx, executemany):
        sink.append(statement.strip())


# ── (a) concurrent writers ──────────────────────────────────────────────

def test_concurrent_writers_do_not_hit_database_is_locked(db_path):
    """Four clients, own engine each, 25 commits apiece — all 100 land.

    Separate engines means separate SQLite connections, i.e. the same
    contention shape as separate processes; the pool cannot quietly
    serialise them for us.
    """
    writers = 4
    per_writer = 25
    errors: list[BaseException] = []
    ready = threading.Barrier(writers)

    def client(idx: int) -> None:
        engine = get_engine(db_path)
        try:
            ready.wait(timeout=10)
            for n in range(per_writer):
                session = get_session(engine)
                try:
                    session.add(_memory(f"client {idx} memory {n}"))
                    session.commit()
                finally:
                    session.close()
        except BaseException as exc:  # noqa: BLE001 — reported below
            errors.append(exc)
        finally:
            engine.dispose()

    threads = [threading.Thread(target=client, args=(i,)) for i in range(writers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert not errors, f"concurrent writes failed: {errors[:3]}"

    engine = get_engine(db_path)
    session = get_session(engine)
    try:
        assert session.query(Memory).count() == writers * per_writer
    finally:
        session.close()
        engine.dispose()


def test_write_transaction_takes_the_lock_up_front(db_path):
    """A flushing session opens with ``BEGIN IMMEDIATE``, not a deferred BEGIN."""
    engine = get_engine(db_path)
    statements: list[str] = []
    _captured_statements(engine, statements)

    session = get_session(engine)
    try:
        session.add(_memory("takes the lock up front"))
        session.commit()
    finally:
        session.close()
        engine.dispose()

    begins = [s for s in statements if s.upper().startswith("BEGIN")]
    assert begins == ["BEGIN IMMEDIATE"]
    assert concurrency.retry_stats()["begin_immediate"] == 1


def test_read_then_write_session_still_begins_immediate(db_path):
    """The read-first-write-later shape is the one that used to deadlock.

    pysqlite leaves a plain SELECT in autocommit, so the flush is still the
    first thing to open a transaction — and it must open it IMMEDIATE.
    """
    engine = get_engine(db_path)
    statements: list[str] = []
    _captured_statements(engine, statements)

    session = get_session(engine)
    try:
        session.query(Memory).count()          # read first
        session.add(_memory("read then write"))  # …then write
        session.commit()
    finally:
        session.close()
        engine.dispose()

    assert [s for s in statements if s.upper().startswith("BEGIN")] == ["BEGIN IMMEDIATE"]


# ── (b) retry with backoff ──────────────────────────────────────────────

def test_write_retries_until_the_other_client_releases(db_path, monkeypatch):
    """A held RESERVED lock is waited out by the backoff loop, not raised.

    ``busy_timeout`` is dialled down to 60 ms so SQLite's own handler gives
    up quickly and the Python-side retry is the thing under test.
    """
    monkeypatch.setattr(concurrency, "BUSY_TIMEOUT_MS", 60)
    engine = get_engine(db_path)

    # check_same_thread=False: the releaser thread below commits it.
    holder = sqlite3.connect(str(db_path), timeout=0.06, check_same_thread=False)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("BEGIN IMMEDIATE")
    _raw_insert(holder, "lockholder", "holder")

    released = threading.Event()

    def release_soon() -> None:
        time.sleep(0.4)
        holder.commit()
        holder.close()
        released.set()

    releaser = threading.Thread(target=release_soon)
    releaser.start()
    try:
        session = get_session(engine)
        try:
            session.add(_memory("waited for the lock"))
            session.commit()
        finally:
            session.close()
    finally:
        releaser.join(timeout=10)
        engine.dispose()

    assert released.is_set()
    stats = concurrency.retry_stats()
    assert stats["retries"] > 0, "the write should have gone through the retry loop"
    assert stats["exhausted"] == 0

    verify = get_engine(db_path)
    session = get_session(verify)
    try:
        titles = {m.title for m in session.query(Memory).all()}
        assert "waited for the lock" in titles
        assert "holder" in titles
    finally:
        session.close()
        verify.dispose()


def test_retry_budget_is_finite(db_path, monkeypatch):
    """A lock nobody releases still raises — after the budget, not forever."""
    monkeypatch.setattr(concurrency, "BUSY_TIMEOUT_MS", 30)
    monkeypatch.setattr(concurrency, "MAX_RETRIES", 2)
    monkeypatch.setattr(concurrency, "RETRY_BASE_DELAY", 0.01)
    engine = get_engine(db_path)

    holder = sqlite3.connect(str(db_path), timeout=0.03)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("BEGIN IMMEDIATE")
    _raw_insert(holder, "stuck", "stuck")

    session = get_session(engine)
    try:
        session.add(_memory("never gets the lock"))
        with pytest.raises(Exception) as excinfo:
            session.commit()
        assert concurrency.is_locked_error(excinfo.value)
        assert concurrency.retry_stats()["exhausted"] > 0
    finally:
        session.rollback()
        session.close()
        holder.rollback()
        holder.close()
        engine.dispose()


def test_run_with_retry_replays_a_unit_of_work():
    """The public helper retries lock errors and re-raises anything else."""
    monkey_calls = {"n": 0}

    def flaky():
        monkey_calls["n"] += 1
        if monkey_calls["n"] < 3:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    concurrency.reset_retry_stats()
    assert concurrency.run_with_retry(flaky) == "ok"
    assert monkey_calls["n"] == 3
    assert concurrency.retry_stats()["retries"] == 2

    def boom():
        raise ValueError("not a lock")

    with pytest.raises(ValueError):
        concurrency.run_with_retry(boom)


def test_busy_snapshot_is_not_retryable():
    """``SQLITE_BUSY_SNAPSHOT`` needs a rollback; retrying it burns budget."""
    plain = sqlite3.OperationalError("database is locked")
    assert concurrency.is_locked_error(plain)

    snapshot = sqlite3.OperationalError("database is locked")
    snapshot.sqlite_errorcode = 517
    assert not concurrency.is_locked_error(snapshot)


# ── (c) readers are not serialised behind writers ───────────────────────

def test_reads_are_not_blocked_by_an_open_write_transaction(db_path, monkeypatch):
    """WAL: a reader sees the pre-write snapshot immediately, never blocks."""
    monkeypatch.setattr(concurrency, "BUSY_TIMEOUT_MS", 100)
    seed_engine = get_engine(db_path)
    seed = get_session(seed_engine)
    try:
        seed.add(_memory("committed before the writer"))
        seed.commit()
    finally:
        seed.close()
        seed_engine.dispose()

    holder = sqlite3.connect(str(db_path), timeout=0.1)
    holder.execute("BEGIN IMMEDIATE")
    _raw_insert(holder, "uncommitted", "uncommitted by a rival writer")

    engine = get_engine(db_path)
    session = get_session(engine)
    try:
        started = time.monotonic()
        rows = session.query(Memory).all()
        elapsed = time.monotonic() - started
        # 100 ms busy_timeout: had the reader been serialised behind the
        # writer it would have raised, not merely lagged.
        assert elapsed < 1.0
        assert [r.title for r in rows] == ["committed before the writer"]
    finally:
        session.close()
        engine.dispose()
        holder.rollback()
        holder.close()


def test_read_only_session_never_takes_the_write_lock(db_path):
    """No ``BEGIN`` at all for a read-only session — the point of item 4.

    Proven twice: no BEGIN reaches the wire, and another client can still
    grab RESERVED while the reading session is open.
    """
    engine = get_engine(db_path)
    statements: list[str] = []
    _captured_statements(engine, statements)

    session = get_session(engine)
    try:
        session.query(Memory).all()
        other = sqlite3.connect(str(db_path), timeout=0.1)
        try:
            other.execute("BEGIN IMMEDIATE")  # would raise if the reader held it
            other.rollback()
        finally:
            other.close()
    finally:
        session.close()
        engine.dispose()

    assert not [s for s in statements if s.upper().startswith("BEGIN")]
    assert concurrency.retry_stats()["begin_immediate"] == 0


# ── (c) the budget is absolute, not multiplied ──────────────────────────

def test_write_deadline_caps_the_total_stall(db_path, monkeypatch):
    """A lock nobody releases costs ``WRITE_DEADLINE_MS``, not N × timeout.

    The Python retry loop sits *on top of* ``busy_timeout``, and the loops
    nest: statement retry inside commit retry. Multiplying those budgets is
    how a 30 s timeout with 5 retries turned into a six-minute stall that
    ended in the same ``OperationalError`` it started with.
    """
    monkeypatch.setattr(concurrency, "BUSY_TIMEOUT_MS", 100)
    monkeypatch.setattr(concurrency, "MAX_RETRIES", 20)
    monkeypatch.setattr(concurrency, "WRITE_DEADLINE_MS", 500)
    monkeypatch.setattr(concurrency, "RETRY_BASE_DELAY", 0.01)
    engine = get_engine(db_path)

    holder = sqlite3.connect(str(db_path), timeout=0.1)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("BEGIN IMMEDIATE")
    _raw_insert(holder, "immovable", "immovable")

    session = get_session(engine)
    started = time.monotonic()
    try:
        session.add(_memory("gives up on time"))
        with pytest.raises(Exception) as excinfo:
            session.commit()
        elapsed = time.monotonic() - started
        assert concurrency.is_locked_error(excinfo.value)
        # 21 attempts × 100 ms would be 2.1 s per loop, twice over.
        assert elapsed < 2.0, f"stalled {elapsed:.1f}s past the 0.5 s budget"
        assert concurrency.retry_stats()["deadline"] > 0
    finally:
        session.rollback()
        session.close()
        holder.rollback()
        holder.close()
        engine.dispose()


def test_nested_retry_loops_share_one_budget(monkeypatch):
    """An inner loop inherits the outer deadline instead of opening its own."""
    monkeypatch.setattr(concurrency, "MAX_RETRIES", 50)
    monkeypatch.setattr(concurrency, "WRITE_DEADLINE_MS", 300)
    monkeypatch.setattr(concurrency, "RETRY_BASE_DELAY", 0.02)

    def always_locked():
        raise sqlite3.OperationalError("database is locked")

    def outer():
        # The shape of a commit retry wrapping a statement retry.
        concurrency._execute_with_retry(always_locked)

    started = time.monotonic()
    with pytest.raises(sqlite3.OperationalError):
        concurrency.run_with_retry(outer)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"two nested budgets, not one: {elapsed:.2f}s"


def test_executemany_is_not_retried_at_the_statement_level(db_path):
    """``executemany`` is not atomic, so a blind replay double-writes.

    pysqlite loops over the parameter list; a failure on row three leaves
    rows one and two applied. Retrying the whole batch re-applies them —
    silently for ``bulk_insert_mappings``, as an ``IntegrityError`` for the
    composite keys ``predictive`` saves. Recovery belongs to
    ``run_with_retry``, which replays the unit of work from a clean
    transaction, so this hook must let the error through untouched.
    """
    # The hazard itself, spelled out against plain sqlite3.
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t(x INTEGER PRIMARY KEY)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.executemany("INSERT INTO t(x) VALUES (?)", [(1,), (2,), (2,), (4,)])
    assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 2
    conn.rollback()
    conn.close()

    # And the hook that must not repeat it.
    engine = get_engine(db_path)
    calls = {"executemany": 0, "execute": 0}

    class _Cursor:
        def executemany(self, statement, parameters):
            calls["executemany"] += 1
            raise sqlite3.OperationalError("database is locked")

        def execute(self, statement, parameters=None):
            calls["execute"] += 1
            raise sqlite3.OperationalError("database is locked")

    try:
        for handler in engine.dialect.dispatch.do_executemany:
            with pytest.raises(sqlite3.OperationalError):
                handler(_Cursor(), "INSERT INTO t VALUES (?)", [(1,)], None)
        assert calls["executemany"] == 1, "the batch must be attempted exactly once"

        # Single statements *are* atomic, and are still retried.
        for handler in engine.dialect.dispatch.do_execute:
            with pytest.raises(sqlite3.OperationalError):
                handler(_Cursor(), "INSERT INTO t VALUES (?)", (1,), None)
        assert calls["execute"] > 1
    finally:
        engine.dispose()


# ── wiring ──────────────────────────────────────────────────────────────

def test_busy_timeout_pragma_is_applied(db_path, monkeypatch):
    """``PRAGMA busy_timeout`` follows the module setting, not a literal."""
    monkeypatch.setattr(concurrency, "BUSY_TIMEOUT_MS", 4321)
    engine = get_engine(db_path)
    try:
        with engine.connect() as conn:
            value = conn.exec_driver_sql("PRAGMA busy_timeout").scalar()
        assert value == 4321
    finally:
        engine.dispose()


def test_unmanaged_sqlite_engine_is_left_alone(tmp_path):
    """The class-level flush hook only touches engines Memee built.

    A host app (or ``memee-team``'s Postgres bind) that happens to share the
    process keeps its own transaction semantics.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from memee.storage.models import Base

    path = tmp_path / "foreign.db"
    engine = create_engine(f"sqlite:///{path}", future=True)
    Base.metadata.create_all(engine)
    statements: list[str] = []
    _captured_statements(engine, statements)

    session = sessionmaker(bind=engine)()
    try:
        session.add(_memory("written through a foreign engine"))
        session.commit()
    finally:
        session.close()
        engine.dispose()

    assert not [s for s in statements if s.upper().startswith("BEGIN IMMEDIATE")]
