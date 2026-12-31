"""Write serialization for many concurrent clients over one SQLite file.

Memee is one database with many writers: the MCP server under Claude Code,
the HTTP connector used from mobile, Osaurus, the CLI, tailnet workers.
SQLite copes with that *if* every writer follows two rules — take the write
lock up front, and back off instead of giving up when someone else holds it.
This module installs both centrally, so no callsite has to know.

Three mechanisms, in the order they matter:

1. **``BEGIN IMMEDIATE`` for write transactions** (``_before_flush``).
   pysqlite defers ``BEGIN`` until the first DML statement, so a transaction
   that reads first and writes later has to *upgrade* a read snapshot into a
   write lock. In WAL mode a failed upgrade is ``SQLITE_BUSY_SNAPSHOT``: the
   busy handler is never invoked and no amount of waiting helps — the whole
   transaction has to be rolled back and replayed. Grabbing the RESERVED
   lock at the start of the flush removes the upgrade step entirely.

   The hook fires on ``Session.before_flush``, i.e. only for sessions that
   have pending INSERT/UPDATE/DELETE work. Read-only sessions never emit
   ``BEGIN`` at all — they stay on pysqlite's autocommit read path — so
   concurrent readers are *not* queued behind a writer. Emitting
   ``BEGIN IMMEDIATE`` unconditionally from ``do_begin`` would do exactly
   that: every SELECT would line up for the write lock, and WAL's whole
   point (readers never block) would be thrown away.

2. **``PRAGMA busy_timeout``** on connect (see ``database.get_engine``).
   This is SQLite's own wait for the *retryable* kind of contention: a
   writer that holds RESERVED while we want it. The busy handler sleeps and
   re-tries inside the C library, which is cheaper and fairer than anything
   we can do from Python.

3. **Statement-level retry with exponential backoff** (``install``).
   Covers what the busy handler cannot: contention that outlives
   ``busy_timeout``, ``SQLITE_LOCKED`` from a shared cache, and the
   ``COMMIT`` itself. Hooked at the dialect's ``do_execute`` family plus a
   ``sqlite3.Connection`` subclass whose ``commit``/``rollback`` retry, so
   *every* path — CLI, MCP server, engine modules, REST API — inherits it
   without touching a single call site. All of those loops share one
   absolute deadline (``WRITE_DEADLINE_MS``) so nesting adds waiting time
   at most once; ``executemany`` is excluded because it is not atomic.

``SQLITE_BUSY_SNAPSHOT`` is deliberately excluded from the retry set: the
same statement can never succeed until the transaction is rolled back, so
re-running it just burns the backoff budget before raising. Mechanism 1
exists precisely so that error stops happening; ``run_with_retry`` is the
escape hatch for callers that want whole-transaction replay instead.
"""

from __future__ import annotations

import logging
import os
import random
import sqlite3
import threading
import time
import weakref
from typing import Any, Callable, TypeVar

from sqlalchemy import event
from sqlalchemy.orm import Session

logger = logging.getLogger("memee.storage.concurrency")

T = TypeVar("T")

# How long SQLite's own busy handler waits before handing us an error.
# 5 s, not the 30 s the engine used to connect with: this wait *multiplies*
# with the Python-side retry budget below, and a client that holds the write
# lock for five seconds on a single-file embedded database is stuck, not
# busy. Overridable for tests and for embedded deployments where failing
# fast beats waiting.
BUSY_TIMEOUT_MS = int(os.environ.get("MEMEE_SQLITE_BUSY_TIMEOUT_MS", "5000"))

# Python-side retries *on top of* the busy handler. Kept small on purpose:
# every attempt already waited ``busy_timeout`` inside SQLite, so this is a
# second line of defence, not the primary wait.
MAX_RETRIES = int(os.environ.get("MEMEE_SQLITE_MAX_RETRIES", "5"))
RETRY_BASE_DELAY = 0.05   # seconds; doubled each attempt
RETRY_MAX_DELAY = 1.0     # seconds; ceiling for a single backoff sleep

# Absolute ceiling on how long *one write* may spend waiting, across every
# retry loop involved in it. Without it the budgets multiply: a statement
# retry (``MAX_RETRIES`` × ``busy_timeout``) nested inside a commit retry
# (again ``MAX_RETRIES`` × ``busy_timeout``) is 36 attempts, i.e. minutes of
# stall before the same error surfaces anyway. The deadline is taken once,
# by the outermost loop, and shared down (see ``_write_deadline``).
# Zero or negative disables it — the old multiplying behaviour.
WRITE_DEADLINE_MS = int(os.environ.get("MEMEE_WRITE_DEADLINE_MS", "10000"))

# How long an exhausted budget keeps applying to the same thread, so the
# ``ROLLBACK`` that SQLAlchemy issues right after a failed write does not
# start a second full budget of its own. Short: the cleanup follows the
# failure in the same call stack, while the *next* real write on this
# thread must get a full budget of its own.
BUDGET_GRACE = 1.0        # seconds

# Primary result codes worth retrying.
_SQLITE_BUSY = 5
_SQLITE_LOCKED = 6
# Extended code: the read snapshot went stale. Retrying the statement is
# pointless — only a rollback + replay can recover.
_SQLITE_BUSY_SNAPSHOT = 517

_LOCKED_MESSAGES = ("database is locked", "database table is locked")

# Engines that went through ``install``. Used to keep the global
# ``before_flush`` hook off sessions that belong to somebody else's engine
# (memee-team's Postgres bind, a host app embedding memee, tests).
_MANAGED_ENGINES: "weakref.WeakSet[Any]" = weakref.WeakSet()

_STATS = {"retries": 0, "exhausted": 0, "begin_immediate": 0, "deadline": 0}

# The write deadline in force on this thread, if any. Thread-local because a
# deadline belongs to one logical write, and every writer here is a thread
# (uvicorn worker, MCP session, CLI main) with its own connection.
_BUDGET = threading.local()


# ── introspection ───────────────────────────────────────────────────────

def busy_timeout_ms() -> int:
    """Current ``PRAGMA busy_timeout`` value in milliseconds.

    Read at connect time (not frozen at import) so tests and embedders can
    monkeypatch ``BUSY_TIMEOUT_MS`` before building an engine.
    """
    return BUSY_TIMEOUT_MS


def retry_stats() -> dict[str, int]:
    """Counters for observability: retries, exhausted budgets, immediates."""
    return dict(_STATS)


def reset_retry_stats() -> None:
    """Zero the counters and drop this thread's write budget.

    (Tests; long-running processes that sample the counters.) Clearing the
    budget matters for the second half: a test that just watched a write run
    out of time would otherwise hand its spent deadline to the next one.
    """
    for key in _STATS:
        _STATS[key] = 0
    _BUDGET.until = None
    _BUDGET.grace = 0.0


def is_locked_error(exc: BaseException) -> bool:
    """True when ``exc`` is a lock conflict that a plain retry can clear.

    Unwraps SQLAlchemy's ``DBAPIError`` and prefers the extended result
    code when the interpreter exposes one (3.11+). ``SQLITE_BUSY_SNAPSHOT``
    reports False: it needs a rollback, not a retry.
    """
    err = getattr(exc, "orig", exc)
    code = getattr(err, "sqlite_errorcode", None)
    if code is not None:
        if code == _SQLITE_BUSY_SNAPSHOT:
            return False
        return (code & 0xFF) in (_SQLITE_BUSY, _SQLITE_LOCKED)
    if not isinstance(err, sqlite3.OperationalError):
        return False
    message = str(err).lower()
    return any(m in message for m in _LOCKED_MESSAGES)


# ── retry core ──────────────────────────────────────────────────────────

def _sleep_backoff(attempt: int, deadline: float) -> None:
    """Exponential backoff with full jitter, capped at ``RETRY_MAX_DELAY``.

    Jitter matters more than the exponent here: without it, N clients that
    collide once keep colliding in lockstep on every retry. The sleep is
    also clipped to what is left of the write deadline, so the last attempt
    starts inside the budget instead of just after it.
    """
    window = min(RETRY_BASE_DELAY * (2 ** attempt), RETRY_MAX_DELAY)
    delay = window * (0.5 + random.random() / 2)
    remaining = deadline - time.monotonic()
    if remaining < delay:
        delay = max(remaining, 0.0)
    if delay:
        time.sleep(delay)


def _write_deadline() -> tuple[float, bool]:
    """``(deadline, owns)`` — the monotonic instant retries must stop by.

    The first retry loop on this thread takes the budget and owns it; every
    loop nested underneath (a statement retry inside a commit retry inside a
    ``run_with_retry`` replay) inherits the *same* instant instead of opening
    a fresh one of its own. That is the whole point: the wait a caller sees
    is ``WRITE_DEADLINE_MS``, not the product of three budgets.

    A spent budget stays visible for ``BUDGET_GRACE`` seconds after a write
    gives up, because what SQLAlchemy does next is issue the ``ROLLBACK``
    for that same failed write — the tail of the write that just ran out of
    time, not a new one entitled to a fresh ten seconds.
    """
    existing = getattr(_BUDGET, "until", None)
    if existing is not None and time.monotonic() < getattr(_BUDGET, "grace", 0.0):
        return existing, False
    if WRITE_DEADLINE_MS <= 0:
        deadline = float("inf")
    else:
        deadline = time.monotonic() + WRITE_DEADLINE_MS / 1000.0
    _BUDGET.until = deadline
    _BUDGET.grace = float("inf")   # in force until this owner releases it
    return deadline, True


def _release_budget(deadline: float, spent: bool) -> None:
    """Hand the thread's budget back — or leave it spent for the cleanup."""
    if spent:
        _BUDGET.until = deadline
        _BUDGET.grace = time.monotonic() + BUDGET_GRACE
    else:
        _BUDGET.until = None
        _BUDGET.grace = 0.0


def _retry(fn: Callable[..., T], args: tuple, kwargs: dict) -> T:
    """Shared retry loop: bounded attempts *and* a bounded wall clock."""
    deadline, owns = _write_deadline()
    spent = False
    try:
        for attempt in range(MAX_RETRIES + 1):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 — re-raised below
                if not is_locked_error(exc):
                    raise
                out_of_time = time.monotonic() >= deadline
                if attempt >= MAX_RETRIES or out_of_time:
                    spent = True
                    _STATS["exhausted"] += 1
                    if out_of_time:
                        _STATS["deadline"] += 1
                        logger.warning(
                            "SQLite write deadline of %d ms expired after %d "
                            "retries; giving up instead of waiting longer",
                            WRITE_DEADLINE_MS, attempt,
                        )
                    raise
                _STATS["retries"] += 1
                logger.debug(
                    "SQLite lock conflict (attempt %d/%d): %s",
                    attempt + 1, MAX_RETRIES, exc,
                )
                _sleep_backoff(attempt, deadline)
        raise AssertionError("unreachable")  # pragma: no cover
    finally:
        if owns:
            _release_budget(deadline, spent)


def run_with_retry(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Call ``fn`` and retry it on a SQLite lock conflict.

    Public helper for whole-unit-of-work replay — the one thing the
    statement-level hook cannot do, because by then SQLAlchemy already owns
    a half-applied transaction. Wrap a *self-contained* callable (opens its
    own session, commits, closes) and it becomes safe under contention::

        run_with_retry(lambda: record_memory(title, content))

    Raises the last ``OperationalError`` once the budget — attempts or
    ``WRITE_DEADLINE_MS``, whichever runs out first — is exhausted.
    """
    return _retry(fn, args, kwargs)


def _execute_with_retry(call: Callable[..., Any], *args: Any) -> bool:
    """Run one cursor call under the retry policy; return True (handled).

    Statement-level retry is safe in SQLite *for single statements*: one
    that fails with ``SQLITE_BUSY`` never partially applies and never rolls
    the surrounding transaction back, so re-running it is a no-op-then-retry,
    not a replay of lost work. ``executemany`` does not have that property
    and is deliberately not routed here (see ``install``).
    """
    _retry(call, args, {})
    return True


class RetryingSQLiteConnection(sqlite3.Connection):
    """``sqlite3.Connection`` whose ``commit``/``rollback`` retry on BUSY.

    Passed as ``connect_args={"factory": ...}``. ``COMMIT`` and ``ROLLBACK``
    are issued by the driver, not through a cursor, so they bypass the
    ``do_execute`` hook — this subclass is the only seam that catches them
    for every caller at once.
    """

    def commit(self) -> None:
        run_with_retry(super().commit)

    def rollback(self) -> None:
        run_with_retry(super().rollback)


# ── BEGIN IMMEDIATE on write ────────────────────────────────────────────

def _raw_connection(sa_connection: Any) -> Any:
    """Return the underlying ``sqlite3.Connection`` behind a SA connection."""
    fairy = sa_connection.connection
    return (
        getattr(fairy, "dbapi_connection", None)
        or getattr(fairy, "driver_connection", None)
        or fairy
    )


def _before_flush(session: Session, flush_context: Any, instances: Any) -> None:
    """Upgrade a flushing session's transaction to ``BEGIN IMMEDIATE``.

    Registered on the ``Session`` *class*, so it covers every session in the
    process — ``storage.get_session``, the MCP server's cached sessionmaker,
    anything an engine module builds — without those files importing us.

    Bails out (leaving the previous behaviour intact) whenever the upgrade
    would be wrong or impossible: non-SQLite bind, an engine we don't manage,
    a savepoint, or a connection that is already inside a transaction —
    either because SQLAlchemy is mid-unit-of-work or because pysqlite
    already opened one for an earlier statement.
    """
    if not (session.new or session.dirty or session.deleted):
        return
    try:
        bind = session.get_bind()
    except Exception:
        return
    engine = getattr(bind, "engine", bind)
    dialect = getattr(engine, "dialect", None)
    if dialect is None or dialect.name != "sqlite":
        return
    if engine not in _MANAGED_ENGINES:
        return
    try:
        if session.in_nested_transaction():
            return
        sa_conn = session.connection()
        raw = _raw_connection(sa_conn)
        if getattr(raw, "in_transaction", False):
            # Already holding a transaction — either a write lock we took
            # earlier (nothing to do) or a read snapshot we must not break.
            return
        sa_conn.exec_driver_sql("BEGIN IMMEDIATE")
        _STATS["begin_immediate"] += 1
    except Exception as exc:  # noqa: BLE001 — best effort, never fatal
        logger.debug("BEGIN IMMEDIATE upgrade skipped: %s", exc)


_session_hooks_installed = False


def _install_session_hooks() -> None:
    """Register the class-level ``before_flush`` listener exactly once."""
    global _session_hooks_installed
    if _session_hooks_installed:
        return
    event.listen(Session, "before_flush", _before_flush)
    _session_hooks_installed = True


# ── engine wiring ───────────────────────────────────────────────────────

def install(engine: Any) -> Any:
    """Wire retry + write-lock hooks onto ``engine``. Idempotent.

    Called from ``storage.database.get_engine``; the engine is remembered in
    a weak set so the class-level flush hook only touches sessions bound to
    engines Memee itself created.
    """
    if engine in _MANAGED_ENGINES:
        return engine

    @event.listens_for(engine, "do_execute")
    def _do_execute(cursor, statement, parameters, context):  # noqa: ANN001
        return _execute_with_retry(cursor.execute, statement, parameters)

    @event.listens_for(engine, "do_execute_no_params")
    def _do_execute_no_params(cursor, statement, context):  # noqa: ANN001
        return _execute_with_retry(cursor.execute, statement)

    @event.listens_for(engine, "do_executemany")
    def _do_executemany(cursor, statement, parameters, context):  # noqa: ANN001
        # No statement-level retry here, on purpose. ``executemany`` is a
        # loop inside pysqlite, not one atomic statement: a failure on the
        # third row leaves the first two applied, so re-running the whole
        # parameter list would insert them twice (``bulk_insert_mappings``
        # in telemetry, ``bulk_save_objects`` in predictive — the latter
        # straight into an IntegrityError on its composite key). Let the
        # error travel up to ``run_with_retry``, which replays the entire
        # unit of work from a clean transaction, or to the caller.
        cursor.executemany(statement, parameters)
        return True

    _MANAGED_ENGINES.add(engine)
    _install_session_hooks()
    return engine
