"""Database initialization, session management, FTS setup.

Two backends (Wave 5.2):

* **SQLite** (default) — one file at ``config.settings.db_path``, WAL mode,
  FTS5 (``memories_fts``) for BM25. Every concurrency mechanism in
  ``storage.concurrency`` (BEGIN IMMEDIATE, busy_timeout, retry) applies.
* **Postgres** — used when ``MEMEE_DATABASE_URL`` is a ``postgresql://`` URL.
  QueuePool, MVCC (no BEGIN IMMEDIATE — ``concurrency`` is dialect-aware and
  no-ops on non-SQLite binds), and a ``tsvector`` + GIN full-text index in
  place of FTS5. The ORM schema is identical; only the FTS layer and the
  connect-time PRAGMAs differ, both guarded by dialect below.
"""

import logging
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session, sessionmaker

from memee import config
from memee.storage import concurrency
from memee.storage.models import Base

logger = logging.getLogger("memee.storage")


def _configured_url() -> str | None:
    """Return a Postgres URL from settings, or None for the SQLite backend.

    Only ``postgresql`` URLs switch the backend; anything else (including an
    accidental ``sqlite://`` in the env) falls through to the file backend so
    a stray value can never silently point the engine somewhere surprising.
    """
    url = config.settings.database_url
    if url and url.startswith("postgresql"):
        return url
    return None


def _exec_ddl_with_retry(engine, statements) -> None:
    """Run one or more DDL statements in a single transaction, lock-safe.

    The legacy bootstrap ALTERs opened a bare connection and swallowed *any*
    ``OperationalError`` — including ``database is locked`` — as if the column
    had been added. Under a live server holding the WAL write lock that
    silently produced a half-migrated DB (a real incident: ``has_conflict``
    never landed). This helper instead:

      * runs inside ``engine.begin()`` (the connection already carries
        ``PRAGMA busy_timeout`` from the connect listener on SQLite), and
      * wraps the whole unit in ``concurrency.run_with_retry`` so a transient
        lock is *retried* to the shared write deadline rather than dropped, and
      * treats only "already exists" / "duplicate column" as benign — a
        persistent lock now surfaces loudly instead of corrupting the schema.

    ``statements`` is a string or an iterable of strings. On Postgres the same
    path works unchanged (no busy_timeout, MVCC means no lock retry needed).
    """
    if isinstance(statements, str):
        statements = (statements,)
    statements = tuple(statements)

    def _run() -> None:
        with engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))

    try:
        concurrency.run_with_retry(_run)
    except (OperationalError, ProgrammingError) as e:
        msg = str(e).lower()
        if "duplicate column" in msg or "already exists" in msg:
            return
        if concurrency.is_locked_error(e):
            # Retries were exhausted against a stuck writer. This is exactly
            # the failure we must NOT swallow — log at warning so a half-
            # migrated DB is visible instead of silent.
            logger.warning("DDL still locked after retries: %s — %s", statements, e)
            raise
        logger.debug("DDL skipped: %s — %s", statements, e)


def _create_all_with_retry(engine) -> None:
    """``Base.metadata.create_all`` made safe for concurrent first-run.

    ``create_all(checkfirst=True)`` is not atomic across processes: two
    entrypoints starting near-simultaneously on a brand-new file both pass the
    existence check and both ``CREATE TABLE``, so the loser crashed with
    ``table ... already exists`` (or ``database is locked`` on the WAL PRAGMA
    the connect listener runs). Since ``init_db`` sits at the top of nearly every
    entrypoint, a first run that fires the SessionStart hook, the MCP server and
    the connector at once lost N-1 processes to an unhandled exception.

    Wrap the whole thing in ``concurrency.run_with_retry`` (a locked connection
    — including the WAL PRAGMA, which runs inside connection acquisition — is
    retried to the shared deadline) and treat ``already exists`` as "a concurrent
    creator won this table": re-run ``create_all``, which now skips the winner's
    tables and fills any gap. Converges instead of crashing; the winner's DB is
    correct and re-init is idempotent once the file exists.
    """
    def _run() -> None:
        for _ in range(8):
            try:
                Base.metadata.create_all(engine, checkfirst=True)
                return
            except (OperationalError, ProgrammingError) as e:
                if "already exists" in str(e).lower():
                    continue  # lost a create race; re-check and fill the gap
                raise
        # One last attempt so a persistent, non-race error surfaces loudly.
        Base.metadata.create_all(engine, checkfirst=True)

    concurrency.run_with_retry(_run)


def get_engine(db_path: Path | None = None):
    """Create a SQLAlchemy engine for the configured backend.

    Postgres when ``MEMEE_DATABASE_URL`` is a ``postgresql://`` URL, otherwise
    the WAL-mode SQLite file at ``db_path`` / ``config.settings.db_path``.
    """
    pg_url = _configured_url()
    if pg_url is not None:
        # QueuePool defaults are sensible for a single Mac serving a handful
        # of MCP clients; ``pool_pre_ping`` recycles connections a restarted
        # Postgres would otherwise hand back dead. No WAL/busy_timeout PRAGMAs
        # — those are SQLite-only. ``concurrency.install`` is still called so
        # the retry wrappers are wired, but its BEGIN IMMEDIATE hook bails on
        # the non-SQLite dialect (MVCC needs no up-front write lock).
        engine = create_engine(
            pg_url,
            echo=False,
            pool_pre_ping=True,
            future=True,
        )
        concurrency.install(engine)
        from memee.storage import classification as _classification
        from memee.storage import revisions as _revisions

        _classification.install()
        _revisions.install()
        return engine

    path = db_path or config.settings.db_path
    # Guard: if the parent exists but is a regular file (user accidentally
    # created ~/.memee as a file), mkdir would raise a raw FileExistsError.
    # Surface a clean, actionable click exception instead.
    if path.parent.exists() and not path.parent.is_dir():
        import click
        raise click.ClickException(
            f"{path.parent} exists but is a file — move or delete it and rerun."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    # `check_same_thread=False` lets FastAPI worker threads share the engine's
    # connection pool. SQLite still serialises writes internally, but without
    # this flag the default sqlite3 binding raises on any cross-thread use.
    # `timeout` gives writers that long to acquire the lock before raising
    # OperationalError — the sqlite3 default of 5 s is too short once several
    # MCP clients share the file. Read from ``concurrency`` at call time so a
    # process (or a test) can dial it down before building the engine.
    # `factory` swaps in a connection whose COMMIT/ROLLBACK retry on BUSY;
    # those two never pass through a cursor, so no other hook can see them.
    busy_ms = concurrency.busy_timeout_ms()
    engine = create_engine(
        f"sqlite:///{path}",
        echo=False,
        connect_args={
            "check_same_thread": False,
            "timeout": busy_ms / 1000,
            "factory": concurrency.RetryingSQLiteConnection,
        },
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        # Read back the mode; on network filesystems (NFS, SMB) WAL silently
        # downgrades to rollback journal and concurrent writers will clobber.
        mode_row = cursor.execute("PRAGMA journal_mode").fetchone()
        mode = (mode_row[0] if mode_row else "").lower()
        if mode != "wal":
            logger.warning(
                "SQLite journal mode is %s, not wal. "
                "On a network filesystem, concurrent writes may fail.",
                mode or "unknown",
            )
        cursor.execute("PRAGMA foreign_keys=ON")
        # Erasure hygiene: `memee forget --purge` is the GDPR / leaked-secret
        # path, and deleting a row only unlinks its pages — the plaintext body
        # lingers in freed pages of the live .db file (recoverable with
        # `strings`) until unrelated writes reuse them. `secure_delete=ON` zeros
        # freed content at the moment it is freed, so a purge (and every prior
        # body edit, which also frees the old body's pages) leaves no residue.
        # Cost is a few extra zeroed pages per delete — negligible for a memory
        # store, and correctness here is the whole point of purge. A DB created
        # before this shipped needs a one-time `VACUUM` to scrub old residue.
        cursor.execute("PRAGMA secure_delete=ON")
        # Mirror the SA-level timeout at the SQLite level so busy_timeout
        # applies even to raw PRAGMA/DDL calls that bypass the engine pool.
        cursor.execute(f"PRAGMA busy_timeout={busy_ms}")
        # R11 concurrency #3: ``synchronous=NORMAL`` (the SQLite docs'
        # recommended setting in WAL mode) drops write p99 by ~34 % vs the
        # default FULL with zero correctness loss in WAL — the WAL log
        # itself still fsyncs at checkpoint, only the per-commit fsync of
        # the WAL header is skipped. Read latency is unchanged because
        # readers never fsync. Validated under macOS APFS + Linux ext4 in
        # the R11 audit.
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

    # Write serialization for concurrent clients (BEGIN IMMEDIATE on flush +
    # exponential-backoff retry on `database is locked`). Installed on the
    # engine and on the ORM Session class, so every caller — CLI, MCP server,
    # engine modules, REST API — inherits it without importing anything.
    concurrency.install(engine)

    # Body history (v2.4.21 — plan 4.1). Also a class-level ``before_flush``
    # listener; ``revisions.install`` deliberately re-runs concurrency's
    # installer first so the BEGIN IMMEDIATE upgrade always dispatches
    # ahead of the snapshot's SELECT. See storage/revisions.py.
    # F1 write-time realm/sensitivity classification on every write path — the
    # central chokepoint that stops personal/confidential content leaking as
    # shareable through a door that forgot to call on_record (REST, transcript
    # miner, dream split, memory-tool). See storage/classification.py. (F4 Pro
    # personal-OFF enforcement is a separate policy gate the write paths call
    # explicitly — it can't be a silent before_flush drop without orphaning the
    # tags/antipattern rows already attached in the same unit of work.)
    from memee.storage import classification as _classification

    _classification.install()

    from memee.storage import revisions as _revisions

    _revisions.install()

    return engine


def _bootstrap_memory_organization_id(engine) -> None:
    """Ensure ``memories.organization_id`` exists and is backfilled.

    Models declare the column, but older DBs created before the multi-tenant
    work predate it. We ALTER TABLE in place if missing, then backfill every
    NULL row — but ONLY if there are NULL rows to fill. Brand-new DBs stay
    untouched so that ``memee init`` can create the org itself with the name
    the user configured (not a hardcoded "default").

    Idempotent; safe to call on every init_db.
    """
    with engine.connect() as conn:
        cols = conn.execute(text("PRAGMA table_info(memories)")).fetchall()
        has_org_col = any(c[1] == "organization_id" for c in cols)

    if not has_org_col:
        _exec_ddl_with_retry(
            engine, "ALTER TABLE memories ADD COLUMN organization_id VARCHAR(36)"
        )

    with engine.connect() as conn:
        # Only backfill if there's actually something to backfill. Keeps
        # brand-new DBs clean so the CLI init flow stays deterministic.
        null_rows = conn.execute(
            text("SELECT COUNT(*) FROM memories WHERE organization_id IS NULL")
        ).scalar() or 0
        if null_rows == 0:
            return

        existing = conn.execute(
            text("SELECT id FROM organizations ORDER BY created_at ASC LIMIT 1")
        ).fetchone()
        if existing is None:
            import uuid
            from datetime import datetime, timezone

            default_id = str(uuid.uuid4())
            conn.execute(
                text(
                    "INSERT INTO organizations (id, name, created_at) "
                    "VALUES (:id, :name, :ts)"
                ),
                {
                    "id": default_id,
                    "name": "default",
                    "ts": datetime.now(timezone.utc),
                },
            )
            conn.commit()
        else:
            default_id = existing[0]

        conn.execute(
            text(
                "UPDATE memories SET organization_id = :oid "
                "WHERE organization_id IS NULL"
            ),
            {"oid": default_id},
        )
        conn.commit()


def _bootstrap_memory_fsrs_light(engine) -> None:
    """Ensure ``memories.half_life`` + ``memories.last_retrieved`` exist (v2.4.5).

    Symmetric with alembic ``c3f9e8a1b4d2_memory_fsrs_light`` so SQLite-
    only deployments converge on the same schema without running
    alembic. Idempotent.
    """
    with engine.connect() as conn:
        cols = {c[1] for c in conn.execute(text("PRAGMA table_info(memories)")).fetchall()}
    if "half_life" not in cols:
        _exec_ddl_with_retry(
            engine,
            "ALTER TABLE memories ADD COLUMN half_life FLOAT NOT NULL DEFAULT 14.0",
        )
    if "last_retrieved" not in cols:
        _exec_ddl_with_retry(
            engine, "ALTER TABLE memories ADD COLUMN last_retrieved DATETIME"
        )


def _bootstrap_memory_alpha_beta(engine) -> None:
    """Ensure ``memories.alpha`` and ``memories.beta`` exist (v2.4.0).

    The model declares both columns; older DBs created before v2.4.0
    don't have them. ALTER TABLE in place if missing, with a NOT NULL
    DEFAULT 1.0 so every existing row starts at Beta(1, 1) — uniform
    prior with posterior mean 0.5. Memories that already accumulated
    validation history get back-filled at first read by
    ``engine.confidence._backfill_alpha_beta`` (preserves the
    posterior mean equal to the legacy confidence_score).

    Idempotent; symmetric with the alembic migration
    ``9c2e187f3ab4_memory_beta_binomial`` so init_db-only deployments
    and alembic-only deployments converge on the same schema.
    """
    with engine.connect() as conn:
        cols = {c[1] for c in conn.execute(text("PRAGMA table_info(memories)")).fetchall()}
    for col_name in ("alpha", "beta"):
        if col_name in cols:
            continue
        _exec_ddl_with_retry(
            engine,
            f"ALTER TABLE memories ADD COLUMN {col_name} FLOAT NOT NULL DEFAULT 1.0",
        )


def _bootstrap_memory_is_authoritative(engine) -> None:
    """Ensure ``memories.is_authoritative`` exists on legacy DBs (v2.3.1).

    The model declares the column; older DBs created before v2.3.1 don't
    have it. ALTER TABLE in place if missing, with a NOT NULL DEFAULT 0
    so every existing row stays non-authoritative (preserves prior
    routing behaviour).

    Idempotent; symmetric with the alembic migration so init_db-only
    deployments and alembic-only deployments converge on the same schema.
    """
    with engine.connect() as conn:
        cols = conn.execute(text("PRAGMA table_info(memories)")).fetchall()
        has_col = any(c[1] == "is_authoritative" for c in cols)
    if has_col:
        return
    _exec_ddl_with_retry(
        engine,
        "ALTER TABLE memories ADD COLUMN is_authoritative "
        "BOOLEAN NOT NULL DEFAULT 0",
    )
    # Best-effort index — same shape as the alembic migration so query plans
    # match between the two upgrade paths.
    _exec_ddl_with_retry(
        engine,
        "CREATE INDEX IF NOT EXISTS ix_memories_authoritative "
        "ON memories(is_authoritative) WHERE is_authoritative = 1",
    )


def _bootstrap_memory_has_conflict(engine) -> None:
    """Ensure ``memories.has_conflict`` exists on legacy DBs (v2.4.22, plan 4.2).

    The model declares the column; DBs created before v2.4.22 don't have it.
    ALTER TABLE in place if missing, with NOT NULL DEFAULT 0 so every existing
    row upgrades conflict-free. Idempotent; symmetric with the alembic
    migration ``a1b2c3d4e5f6_memory_has_conflict`` so init_db-only and
    alembic-only deployments converge on the same schema.
    """
    with engine.connect() as conn:
        cols = conn.execute(text("PRAGMA table_info(memories)")).fetchall()
        if any(c[1] == "has_conflict" for c in cols):
            return
    # Lock-safe: a live server holding the WAL write lock must not make this
    # ALTER silently vanish (the incident that motivated the retry helper).
    _exec_ddl_with_retry(
        engine,
        "ALTER TABLE memories ADD COLUMN has_conflict "
        "BOOLEAN NOT NULL DEFAULT 0",
    )


def _bootstrap_brain_column(engine) -> None:
    """Ensure ``memories.brain_id`` exists on legacy SQLite DBs (Wave 5.3).

    Adds the column if missing and backfills the pre-existing rows to the
    default brain *once* (only right after the ALTER — new NULLs from raw
    inserts read as the default brain via ``storage.brains.brain_clause``, so
    there is no per-init churn). Symmetric with the alembic migration
    ``b2c3d4e5f6a7_brain_namespacing`` so both upgrade paths converge.
    """
    with engine.connect() as conn:
        cols = {
            c[1] for c in conn.execute(text("PRAGMA table_info(memories)")).fetchall()
        }
    if "brain_id" in cols:
        return
    _exec_ddl_with_retry(
        engine, "ALTER TABLE memories ADD COLUMN brain_id VARCHAR(36)"
    )
    from memee.storage.models import DEFAULT_BRAIN_ID

    _exec_ddl_with_retry(
        engine,
        f"UPDATE memories SET brain_id = '{DEFAULT_BRAIN_ID}' "
        "WHERE brain_id IS NULL",
    )


def _bootstrap_memory_realm_sensitivity(engine) -> None:
    """Ensure ``memories.realm`` / ``memories.sensitivity`` exist (F1).

    The model declares both; DBs created before F1 don't have them. ALTER in
    place if missing, with NOT NULL defaults so every legacy row converges on
    ``professional`` / ``internal`` — the exact pre-F1 behaviour (every memory
    was institutional knowledge, shareable within work agents). Idempotent;
    symmetric with the alembic migration ``c4d5e6f7a8b9_realms_and_policy`` so
    both upgrade paths converge on the same schema.
    """
    with engine.connect() as conn:
        cols = {
            c[1] for c in conn.execute(text("PRAGMA table_info(memories)")).fetchall()
        }
    if "realm" not in cols:
        _exec_ddl_with_retry(
            engine,
            "ALTER TABLE memories ADD COLUMN realm "
            "VARCHAR(20) NOT NULL DEFAULT 'professional'",
        )
    if "sensitivity" not in cols:
        _exec_ddl_with_retry(
            engine,
            "ALTER TABLE memories ADD COLUMN sensitivity "
            "VARCHAR(20) NOT NULL DEFAULT 'internal'",
        )
    # Indexes — same shape as the alembic migration so query plans match.
    _exec_ddl_with_retry(
        engine,
        "CREATE INDEX IF NOT EXISTS ix_memories_realm ON memories(realm)",
    )
    _exec_ddl_with_retry(
        engine,
        "CREATE INDEX IF NOT EXISTS ix_memories_realm_sensitivity "
        "ON memories(realm, sensitivity)",
    )


def _bootstrap_context_brain(engine) -> None:
    """Ensure ``context_blobs.brain_id`` exists on legacy DBs (iter-8 fix).

    context_blobs shipped (v2.4.20) before brain namespacing reached it, so a
    handoff written under one brain was visible under another. Nullable column
    (a NULL reads as the default brain via ``context_store``'s ``_brain_clause``),
    so legacy rows stay visible in the default brain. Idempotent.
    """
    with engine.connect() as conn:
        cols = {
            c[1]
            for c in conn.execute(
                text("PRAGMA table_info(context_blobs)")
            ).fetchall()
        }
    if not cols or "brain_id" in cols:
        return
    _exec_ddl_with_retry(
        engine, "ALTER TABLE context_blobs ADD COLUMN brain_id VARCHAR(36)"
    )


def _bootstrap_context_resolved_reason(engine) -> None:
    """Ensure ``context_blobs.resolved_reason`` exists on legacy DBs.

    Backs the context-store hygiene pass (2026-09-24 audit: all 272
    existing blobs were ``open``, none ever resolved): write-time
    auto-supersede and ``memee context prune`` both need somewhere to
    record *why* a blob left the open list ("superseded by [ctx:…]",
    "aged out"). Nullable text column, idempotent ALTER. Symmetric with
    the alembic migration for DBs that only ever go through init_db.
    """
    with engine.connect() as conn:
        cols = {
            c[1]
            for c in conn.execute(
                text("PRAGMA table_info(context_blobs)")
            ).fetchall()
        }
    if not cols or "resolved_reason" in cols:
        return
    _exec_ddl_with_retry(
        engine, "ALTER TABLE context_blobs ADD COLUMN resolved_reason TEXT"
    )


def _bootstrap_retired_dates(engine) -> None:
    """Date the memories that merges retired without one (before 2026-12-29).

    Readers that filter on ``deprecated_at`` still took them for current.
    """
    undated = "maturity = 'deprecated' AND deprecated_at IS NULL"
    with engine.connect() as conn:
        if not conn.execute(text(f"SELECT 1 FROM memories WHERE {undated} LIMIT 1")).first():
            return
    _exec_ddl_with_retry(
        engine,
        "UPDATE memories SET deprecated_at = COALESCE(updated_at, created_at) "
        f"WHERE {undated}",
    )


def _bootstrap_profile_project(engine) -> None:
    """Ensure ``profile_facts.project`` exists on legacy DBs (nullable)."""
    with engine.connect() as conn:
        cols = {
            c[1]
            for c in conn.execute(
                text("PRAGMA table_info(profile_facts)")
            ).fetchall()
        }
    if not cols or "project" in cols:
        return
    _exec_ddl_with_retry(
        engine, "ALTER TABLE profile_facts ADD COLUMN project VARCHAR(200)"
    )


def _bootstrap_insight_events(engine) -> None:
    """Ensure the ``insight_events`` table exists on legacy DBs.

    ``create_all`` above already materialises it on any DB it can reach, but
    the insight brief reads this table on every run, so a DB that came up
    while another process held the write lock must not lose it silently.
    ``CREATE TABLE IF NOT EXISTS`` through the retrying DDL helper is the same
    belt-and-braces the other bootstraps use; symmetric with the alembic
    migration ``a3c81f2e9d47_insight_events``. Idempotent.
    """
    _exec_ddl_with_retry(
        engine,
        """
        CREATE TABLE IF NOT EXISTS insight_events (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            brain_id VARCHAR(36) REFERENCES brains(id),
            key VARCHAR(500) NOT NULL,
            memory_id VARCHAR(36),
            status VARCHAR(20) NOT NULL DEFAULT 'shown',
            until DATETIME,
            created_at DATETIME
        )
        """,
    )


def _bootstrap_interview_questions(engine) -> None:
    """Ensure the ``interview_questions`` table exists on legacy DBs.

    ``memee interview`` reads this table before it opens its mouth — the
    one-question-a-day cap, the permanent skips and the snoozes all live here.
    A missing table would mean an *un-capped* interview, which is exactly the
    failure mode the feature must never have, so the same belt-and-braces
    ``CREATE TABLE IF NOT EXISTS`` the other bootstraps use applies here.
    Symmetric with the alembic migration
    ``b8d4f2a91c63_interview_questions``. Idempotent.
    """
    _exec_ddl_with_retry(
        engine,
        """
        CREATE TABLE IF NOT EXISTS interview_questions (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            brain_id VARCHAR(36) REFERENCES brains(id),
            key VARCHAR(500) NOT NULL,
            question TEXT NOT NULL,
            kind VARCHAR(30) NOT NULL,
            memory_ref VARCHAR(36),
            status VARCHAR(20) NOT NULL DEFAULT 'asked',
            until DATETIME,
            asked_at DATETIME,
            answered_at DATETIME,
            answered_memory_id VARCHAR(36)
        )
        """,
    )


def _bootstrap_dedup_judgements(engine) -> None:
    """Ensure the ``dedup_judgements`` table exists on legacy DBs.

    ``engine.dedup_judge`` reads/writes this table to avoid re-asking the
    local LLM about a pair it already resolved as distinct. A missing table
    would just mean the cache silently misses (re-asking every run) rather
    than a hard failure, but the belt-and-braces ``CREATE TABLE IF NOT
    EXISTS`` is the same pattern the other bootstraps use. Symmetric with the
    alembic migration ``b1c2d3e4f5a6_dedup_judgements``. Idempotent.
    """
    _exec_ddl_with_retry(
        engine,
        """
        CREATE TABLE IF NOT EXISTS dedup_judgements (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            brain_id VARCHAR(36) REFERENCES brains(id),
            kind VARCHAR(20) NOT NULL,
            id_a VARCHAR(36) NOT NULL,
            id_b VARCHAR(36) NOT NULL,
            verdict VARCHAR(20) NOT NULL,
            score FLOAT,
            created_at DATETIME
        )
        """,
    )


def _bootstrap_brain_policy(engine) -> None:
    """Ensure ``brains.policy`` exists on legacy DBs (F1).

    Nullable JSON (TEXT on SQLite); a NULL value reads as the default policy
    via ``storage.realms.current_brain_policy``, so a brain created before this
    column existed behaves exactly as before. Idempotent; symmetric with the
    alembic migration ``c4d5e6f7a8b9_realms_and_policy``.
    """
    with engine.connect() as conn:
        cols = {
            c[1] for c in conn.execute(text("PRAGMA table_info(brains)")).fetchall()
        }
    if "policy" in cols:
        return
    _exec_ddl_with_retry(
        engine, "ALTER TABLE brains ADD COLUMN policy JSON"
    )


def _ensure_brains(engine) -> None:
    """Seed the default brain and the active brain (``MEMEE_BRAIN``) rows.

    Dialect-agnostic (runs on SQLite and Postgres). The default brain's FK
    target must exist before any memory is written, and a non-default active
    brain must exist before writes land in it. Idempotent — deterministic
    ids mean a re-run finds the rows already present.
    """
    from memee.storage.brains import ensure_brain
    from memee.storage.models import (
        DEFAULT_BRAIN_ID,
        DEFAULT_BRAIN_NAME,
        brain_slug,
    )

    factory = sessionmaker(bind=engine)
    session = factory()
    try:
        ensure_brain(session, DEFAULT_BRAIN_NAME)
        import os as _os

        active = _os.environ.get("MEMEE_BRAIN", "").strip()
        if active and brain_slug(active) != DEFAULT_BRAIN_ID:
            ensure_brain(session, active)
        session.commit()
    except Exception as e:  # noqa: BLE001 — must not break init on a race
        session.rollback()
        logger.debug("brain seeding skipped: %s", e)
    finally:
        session.close()


def _init_pg_fts(engine) -> None:
    """Postgres full-text search: a ``tsvector`` column + GIN index + a
    trigger that keeps it in sync — the dialect-appropriate stand-in for
    SQLite's ``memories_fts`` FTS5 table. Only ever called on a Postgres
    bind (see ``init_db``). Idempotent; safe to re-run.

    The weights mirror the FTS5 column set: title (A) > content (B) >
    summary (C) > tags (D), so ``ts_rank`` privileges a title hit the way
    the SQLite ranker's title-phrase boost does. Embeddings/vector search
    stays dialect-agnostic (numpy over loaded rows); pgvector is a future
    upgrade — see the TODO in ``search._vector_topk`` callers.
    """
    # TODO(pgvector): when the corpus outgrows in-process numpy cosine,
    # store embeddings in a ``vector`` column with an IVFFlat/HNSW index and
    # push the top-k into SQL. Until then the embedding path is unchanged.
    #
    # Each statement is executed separately — the plpgsql function body holds
    # its own semicolons, so a naive ``split(';')`` would tear it apart.
    statements = (
        "ALTER TABLE memories ADD COLUMN IF NOT EXISTS search_vector tsvector",
        "CREATE INDEX IF NOT EXISTS ix_memories_search_vector "
        "ON memories USING GIN (search_vector)",
        # The weight expression, shared by the trigger and the backfill.
        "CREATE OR REPLACE FUNCTION memories_search_vector_update() "
        "RETURNS trigger AS $$ "
        "begin "
        "  new.search_vector := "
        "    setweight(to_tsvector('english', coalesce(new.title, '')), 'A') || "
        "    setweight(to_tsvector('english', coalesce(new.content, '')), 'B') || "
        "    setweight(to_tsvector('english', coalesce(new.summary, '')), 'C') || "
        "    setweight(to_tsvector('english', coalesce(new.tags::text, '')), 'D'); "
        "  return new; "
        "end "
        "$$ LANGUAGE plpgsql",
        "DROP TRIGGER IF EXISTS memories_search_vector_trg ON memories",
        "CREATE TRIGGER memories_search_vector_trg "
        "BEFORE INSERT OR UPDATE OF title, content, summary, tags ON memories "
        "FOR EACH ROW EXECUTE FUNCTION memories_search_vector_update()",
        "UPDATE memories SET search_vector = "
        "  setweight(to_tsvector('english', coalesce(title, '')), 'A') || "
        "  setweight(to_tsvector('english', coalesce(content, '')), 'B') || "
        "  setweight(to_tsvector('english', coalesce(summary, '')), 'C') || "
        "  setweight(to_tsvector('english', coalesce(tags::text, '')), 'D') "
        "WHERE search_vector IS NULL",
    )
    with engine.begin() as conn:
        for stmt in statements:
            conn.execute(text(stmt))


def _bootstrap_porter_tokenizer(engine) -> None:
    """R11 native: rebuild the FTS5 index with ``porter unicode61`` if the
    existing index uses plain ``unicode61``. SQLite doesn't allow ALTERing
    a virtual table's tokenizer in place, so we drop + recreate + reindex.

    Idempotent: introspects ``sqlite_master`` for the current CREATE
    statement and skips when the porter tokenizer is already in place.
    The reindex itself replays every memory through the new tokenizer in
    one transaction; cost is O(N) but happens once per DB.
    """
    with engine.connect() as conn:
        try:
            row = conn.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type='table' AND name='memories_fts'"
                )
            ).fetchone()
        except Exception:
            return
        if row is None:
            return
        ddl = (row[0] or "").lower()
        if "porter" in ddl:
            return
        # Drop and recreate. Triggers reference the FTS table by name, so we
        # must drop them too and re-create on the way out.
        try:
            conn.execute(text("DROP TRIGGER IF EXISTS memories_fts_ai"))
            conn.execute(text("DROP TRIGGER IF EXISTS memories_fts_au"))
            conn.execute(text("DROP TRIGGER IF EXISTS memories_fts_ad"))
            conn.execute(text("DROP TABLE IF EXISTS memories_fts"))
            conn.execute(text("""
                CREATE VIRTUAL TABLE memories_fts USING fts5(
                    title, content, summary, tags,
                    content='memories',
                    content_rowid='rowid',
                    tokenize='porter unicode61'
                )
            """))
            conn.execute(text("""
                CREATE TRIGGER IF NOT EXISTS memories_fts_ai
                AFTER INSERT ON memories BEGIN
                    INSERT INTO memories_fts(rowid, title, content, summary, tags)
                    VALUES (new.rowid, new.title, new.content, new.summary,
                            COALESCE(new.tags, '[]'));
                END
            """))
            conn.execute(text("""
                CREATE TRIGGER IF NOT EXISTS memories_fts_au
                AFTER UPDATE OF title, content, summary, tags ON memories BEGIN
                    INSERT INTO memories_fts(
                        memories_fts, rowid, title, content, summary, tags
                    )
                    VALUES ('delete', old.rowid, old.title, old.content,
                            old.summary, COALESCE(old.tags, '[]'));
                    INSERT INTO memories_fts(rowid, title, content, summary, tags)
                    VALUES (new.rowid, new.title, new.content, new.summary,
                            COALESCE(new.tags, '[]'));
                END
            """))
            conn.execute(text("""
                CREATE TRIGGER IF NOT EXISTS memories_fts_ad
                AFTER DELETE ON memories BEGIN
                    INSERT INTO memories_fts(
                        memories_fts, rowid, title, content, summary, tags
                    )
                    VALUES ('delete', old.rowid, old.title, old.content,
                            old.summary, COALESCE(old.tags, '[]'));
                END
            """))
            # Replay every memory into the new tokenizer.
            conn.execute(text("""
                INSERT INTO memories_fts(rowid, title, content, summary, tags)
                SELECT rowid, title, content, summary, COALESCE(tags, '[]')
                FROM memories
            """))
            conn.commit()
            logger.info("Migrated memories_fts to porter unicode61 tokenizer")
        except Exception as e:
            logger.warning("Porter tokenizer migration failed: %s", e)


def _bootstrap_r10_indexes(engine) -> None:
    """R10 DB-audit recommendations applied as idempotent ``CREATE INDEX
    IF NOT EXISTS`` migrations on legacy DBs. ``Base.metadata.create_all``
    already creates them on fresh DBs, but legacy DBs miss them.

    Two indexes are also dropped here:
      * ``ix_search_events_accepted`` — superseded by a partial index that
        only covers rows where the LTR mining query actually selects.
      * old non-partial replacement of the same.
    The partial index is then created via raw SQL since SQLAlchemy 2.0
    does not yet emit the WHERE clause through Index() on SQLite cleanly.
    """
    statements = (
        # research_iterations + learning_snapshots indexes were dropped in
        # v2.0.0 with the research engine and the dashboard's snapshots feed.
        "CREATE INDEX IF NOT EXISTS ix_anti_patterns_severity "
        "  ON anti_patterns(severity)",
        "CREATE INDEX IF NOT EXISTS ix_memory_validations_created_at "
        "  ON memory_validations(created_at)",
        # Partial: LTR training query is the only consumer; non-partial wastes
        # space on every row where accepted is NULL (the vast majority).
        "CREATE INDEX IF NOT EXISTS ix_search_events_accepted_partial "
        "  ON search_events(accepted_memory_id) "
        "  WHERE accepted_memory_id IS NOT NULL",
        # Partial: only rows with a source_agent set need to participate in
        # the /agents grouping query.
        "CREATE INDEX IF NOT EXISTS ix_memories_source_agent "
        "  ON memories(source_agent) WHERE source_agent IS NOT NULL",
        # Drop the superseded non-partial index; the partial replaces it.
        "DROP INDEX IF EXISTS ix_search_events_accepted",
        # Per-prompt hook: "bullets this session already saw" (brief_trim).
        # Runs after _bootstrap_search_event_ranker_columns, which adds the
        # session_id column to legacy DBs. Alembic: d4e5f6a7b8c9.
        "CREATE INDEX IF NOT EXISTS ix_search_events_session_created "
        "  ON search_events(session_id, created_at)",
    )
    with engine.connect() as conn:
        for stmt in statements:
            try:
                conn.execute(text(stmt))
            except Exception as e:
                logger.debug("R10 index migration skipped: %s — %s", stmt[:60], e)
        conn.commit()


def _bootstrap_search_event_ranker_columns(engine) -> None:
    """R9 LTR: add ``ranker_version`` and ``ranker_model_id`` to legacy
    ``search_events`` rows. Idempotent."""
    with engine.connect() as conn:
        cols = conn.execute(text("PRAGMA table_info(search_events)")).fetchall()
        names = {c[1] for c in cols}
    if "ranker_version" not in names:
        _exec_ddl_with_retry(
            engine,
            "ALTER TABLE search_events ADD COLUMN ranker_version VARCHAR(40)"
            " DEFAULT 'rrf_v1'",
        )
    if "ranker_model_id" not in names:
        _exec_ddl_with_retry(
            engine,
            "ALTER TABLE search_events ADD COLUMN ranker_model_id VARCHAR(36)",
        )
    if "actor_agent" not in names:
        # Per-agent adoption: which agent issued each search. Symmetric with the
        # alembic migration f1a2b3c4d5e6_search_event_actor_agent.
        _exec_ddl_with_retry(
            engine,
            "ALTER TABLE search_events ADD COLUMN actor_agent VARCHAR(120)",
        )
    if "session_id" not in names:
        # Implicit outcome learning: which conversation was shown this
        # briefing. Symmetric with the alembic migration
        # c7e4b1a29d53_search_event_outcome_learning.
        _exec_ddl_with_retry(
            engine,
            "ALTER TABLE search_events ADD COLUMN session_id VARCHAR(255)",
        )
    if "outcome_learned_at" not in names:
        # The once-only marker for outcome learning (same migration).
        _exec_ddl_with_retry(
            engine,
            "ALTER TABLE search_events ADD COLUMN outcome_learned_at DATETIME",
        )


def _bootstrap_memory_connection_expiry(engine) -> None:
    """Add ``expires_at`` to ``memory_connections`` on legacy DBs (R9 graph
    work: time-bounded supersession edges). Idempotent.
    """
    with engine.connect() as conn:
        cols = conn.execute(text("PRAGMA table_info(memory_connections)")).fetchall()
        has_expires = any(c[1] == "expires_at" for c in cols)
    if not has_expires:
        _exec_ddl_with_retry(
            engine, "ALTER TABLE memory_connections ADD COLUMN expires_at DATETIME"
        )


def _bootstrap_memory_status(engine) -> None:
    """Ensure ``memories.status`` exists on legacy DBs (v2.4.21, plan 4.4).

    ALTER TABLE in place with ``NOT NULL DEFAULT 'active'`` so every
    pre-staging row stays visible. The failure mode we are protecting
    against is a migration that silently hides the knowledge base, so the
    default fails open, never closed.

    Idempotent; symmetric with the alembic migration
    ``f3c082a5be14_memory_status_staging`` so init_db-only and
    alembic-only deployments converge on the same schema.
    """
    with engine.connect() as conn:
        cols = {
            c[1]
            for c in conn.execute(text("PRAGMA table_info(memories)")).fetchall()
        }
    if "status" not in cols:
        _exec_ddl_with_retry(
            engine,
            "ALTER TABLE memories ADD COLUMN status "
            "VARCHAR(20) NOT NULL DEFAULT 'active'",
        )
    _exec_ddl_with_retry(
        engine,
        "CREATE INDEX IF NOT EXISTS ix_memories_staged "
        "ON memories(status) WHERE status = 'staged'",
    )


def init_db(engine=None):
    """Create all tables + the dialect-appropriate full-text index.

    SQLite gets the FTS5 virtual table + sync triggers and the legacy-column
    bootstraps; Postgres gets the ``tsvector`` + GIN setup. Brain seeding and
    the alembic stamp run afterwards, guarded by dialect.
    """
    engine = engine or get_engine()
    dialect = engine.dialect.name

    # Engine modules that define their own SQLAlchemy models must be
    # imported before ``create_all`` so they register with ``Base.metadata``.
    # Without this, a fresh DB never gets ``impact_events`` and any code
    # path that reaches ``record_impact`` (the API, the feedback loop, the
    # CLI ``learn`` command) trips ``no such table: impact_events``.
    # Add new engine-side models here when the codebase grows.
    from memee.engine import impact  # noqa: F401  (registers ImpactEvent)

    _create_all_with_retry(engine)

    if dialect != "sqlite":
        # Postgres backend (Wave 5.2): tsvector FTS + brain seeding, then
        # done. No FTS5, no PRAGMA-based legacy bootstraps (create_all already
        # produced every column from ``models.py``), no sqlite_master stamp.
        if dialect == "postgresql":
            _init_pg_fts(engine)
        _ensure_brains(engine)
        return engine

    with engine.connect() as conn:
        # FTS5 virtual table for full-text search on memories.
        # R11 native research: ``porter unicode61`` (Snowball stemmer over
        # the unicode61 word-splitter) measured +3.07 nDCG@10, +3.7
        # Recall@10, +1.1 MRR on the 55-q retrieval_eval harness vs the
        # plain ``unicode61`` default — same index size, same query
        # latency. The stemmer collapses morphological variants
        # (validate / validates / validated, optimize / optimizing /
        # optimization) so agent-task queries hit memories that share an
        # intent but not the exact surface form. Legacy DBs migrate via
        # ``_bootstrap_porter_tokenizer`` below.
        conn.execute(text("""
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                title, content, summary, tags,
                content='memories',
                content_rowid='rowid',
                tokenize='porter unicode61'
            )
        """))

        # Auto-sync FTS on INSERT
        conn.execute(text("""
            CREATE TRIGGER IF NOT EXISTS memories_fts_ai
            AFTER INSERT ON memories BEGIN
                INSERT INTO memories_fts(rowid, title, content, summary, tags)
                VALUES (new.rowid, new.title, new.content, new.summary,
                        COALESCE(new.tags, '[]'));
            END
        """))

        # Auto-sync FTS on UPDATE. Gate on the text-indexed columns only —
        # confidence_score / last_applied_at / application_count changes are
        # hot paths (router feedback bumps) and must NOT trigger a full
        # delete+reinsert of the FTS row. Without the column filter, at 100K
        # memories FTS rebuilds dominate write time.
        conn.execute(text("""
            CREATE TRIGGER IF NOT EXISTS memories_fts_au
            AFTER UPDATE OF title, content, summary, tags ON memories BEGIN
                INSERT INTO memories_fts(
                    memories_fts, rowid, title, content, summary, tags
                )
                VALUES ('delete', old.rowid, old.title, old.content,
                        old.summary, COALESCE(old.tags, '[]'));
                INSERT INTO memories_fts(rowid, title, content, summary, tags)
                VALUES (new.rowid, new.title, new.content, new.summary,
                        COALESCE(new.tags, '[]'));
            END
        """))

        # Auto-sync FTS on DELETE
        conn.execute(text("""
            CREATE TRIGGER IF NOT EXISTS memories_fts_ad
            AFTER DELETE ON memories BEGIN
                INSERT INTO memories_fts(
                    memories_fts, rowid, title, content, summary, tags
                )
                VALUES ('delete', old.rowid, old.title, old.content,
                        old.summary, COALESCE(old.tags, '[]'));
            END
        """))

        conn.commit()

    # Backfill multi-tenant column on legacy DBs (idempotent). Must run after
    # Base.metadata.create_all so the table exists, but before alembic stamp.
    _bootstrap_memory_organization_id(engine)
    _bootstrap_memory_connection_expiry(engine)
    _bootstrap_search_event_ranker_columns(engine)
    _bootstrap_r10_indexes(engine)
    _bootstrap_porter_tokenizer(engine)
    _bootstrap_memory_is_authoritative(engine)
    _bootstrap_memory_alpha_beta(engine)
    _bootstrap_memory_fsrs_light(engine)
    _bootstrap_memory_status(engine)
    _bootstrap_memory_has_conflict(engine)
    _bootstrap_brain_column(engine)
    _bootstrap_memory_realm_sensitivity(engine)
    _bootstrap_brain_policy(engine)
    _bootstrap_context_brain(engine)
    _bootstrap_context_resolved_reason(engine)
    _bootstrap_profile_project(engine)
    _bootstrap_retired_dates(engine)
    _bootstrap_insight_events(engine)
    _bootstrap_interview_questions(engine)
    _bootstrap_dedup_judgements(engine)

    # Seed the default + active brain rows (FK targets for ``brain_id``).
    _ensure_brains(engine)

    # Stamp alembic head if the version table is empty / missing. This keeps
    # both paths (init_db-only and alembic-only) interoperable — without this
    # stamp a later `alembic upgrade head` would fail with "table already exists".
    # Guarded: pipx installs don't ship alembic.ini, and that's fine.
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name='alembic_version'")
            ).fetchone()
            needs_stamp = row is None
            if not needs_stamp:
                count = conn.execute(text("SELECT COUNT(*) FROM alembic_version")).scalar()
                needs_stamp = (count or 0) == 0

        if needs_stamp:
            from alembic import command
            from alembic.config import Config

            # alembic.ini lives at the project root (two parents up from src/memee/storage/)
            ini_path = Path(__file__).resolve().parents[3] / "alembic.ini"
            if ini_path.exists():
                cfg = Config(str(ini_path))
                # Silence alembic's INFO chatter ("Context impl SQLiteImpl",
                # "Running stamp_revision …") — on a first-run init_db those
                # lines read like errors to a new user.
                import logging as _logging
                _alog = _logging.getLogger("alembic")
                _prev = _alog.level
                _alog.setLevel(_logging.WARNING)
                try:
                    command.stamp(cfg, "head")
                finally:
                    _alog.setLevel(_prev)
    except Exception:
        # Best-effort; a missing alembic.ini or any stamp error must not break
        # regular init_db() usage in production installs.
        pass

    _write_schema_stamp(engine)
    return engine


# ── Fast open for hooks ──
#
# ``init_db`` is idempotent but not free: create_all plus ~20 PRAGMA-probing
# bootstraps cost ~0.1-0.3 s, and the per-prompt hook paid it on every
# prompt. A full ``init_db`` now ends by writing a fingerprint of the schema
# it converged to into ``PRAGMA user_version``; :func:`init_db_fast` reads
# that one integer and skips the work when it matches. Any change to the ORM
# metadata (a column, an index, a table) or a package upgrade changes the
# fingerprint, so the next open after it runs the full bootstrap again.

#: Bump when a bootstrap changes the schema without changing ``models.py``
#: (an FTS trigger, a raw-SQL partial index, a data backfill).
_BOOTSTRAP_REV = 2


def schema_stamp() -> int:
    """Positive 31-bit fingerprint of the schema ``init_db`` produces."""
    import zlib

    from memee import __version__
    from memee.engine import impact  # noqa: F401  (registers ImpactEvent)

    # Only Memee's own models: a plugin (``memee_team``) registers its tables
    # on the same metadata when it happens to be imported, and a stamp that
    # depended on import order would flip between processes and never hold.
    tables = {
        m.local_table.name: m.local_table
        for m in Base.registry.mappers
        if m.class_.__module__.startswith("memee.")
        and m.local_table is not None
    }
    parts = [__version__, str(_BOOTSTRAP_REV)]
    for name in sorted(tables):
        table = tables[name]
        parts.append(name)
        parts.extend(sorted(c.name for c in table.columns))
        parts.extend(sorted(ix.name or "" for ix in table.indexes))
    return (zlib.crc32("|".join(parts).encode()) & 0x7FFFFFFF) or 1


def _write_schema_stamp(engine) -> None:
    if engine.dialect.name != "sqlite":
        return
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {schema_stamp()}")
            conn.commit()
    except Exception as e:  # a locked DB just means the next open re-checks
        logger.debug("schema stamp not written: %s", e)


def init_db_fast(engine=None):
    """``init_db`` for hot paths: skip the bootstrap when the schema is current.

    One ``PRAGMA user_version`` read against :func:`schema_stamp`. A fresh,
    legacy, or just-upgraded DB (no stamp, old stamp) gets the full
    :func:`init_db`; so does every non-SQLite backend.
    """
    engine = engine or get_engine()
    if engine.dialect.name != "sqlite":
        return init_db(engine)
    try:
        with engine.connect() as conn:
            current = conn.exec_driver_sql("PRAGMA user_version").scalar()
        if current and int(current) == schema_stamp():
            return engine
    except Exception:
        pass
    return init_db(engine)


def get_session(engine=None) -> Session:
    """Create a new database session."""
    engine = engine or get_engine()
    factory = sessionmaker(bind=engine)
    return factory()
