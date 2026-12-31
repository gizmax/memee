"""Wave 5.2: Postgres backend.

Postgres is not available in CI, so the bulk of these tests exercise the
*dialect-branching* logic and the *SQL/expression generation* without a live
server. A live round-trip runs only when ``MEMEE_TEST_PG_URL`` is set (a
``postgresql://`` URL to a throwaway database).
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from memee import config
from memee.engine import search
from memee.storage import concurrency
from memee.storage.database import _configured_url, get_engine, init_db


# ── FTS expression generation (pure, no DB) ──


def test_fts_terms_sqlite_strips_fts5_syntax():
    assert search._fts_terms('foo (bar) "baz"*', "sqlite") == ["foo", "bar", "baz"]


def test_fts_terms_postgres_strips_tsquery_ops():
    # &, |, !, : are tsquery operators and must not leak into to_tsquery.
    assert search._fts_terms("foo & bar | baz:qux", "postgresql") == [
        "foo",
        "bar",
        "bazqux",
    ]


def test_fts_query_sqlite_shape():
    terms = ["foo", "bar"]
    assert search._fts_query("sqlite", terms, "AND") == '"foo" AND "bar"'
    assert search._fts_query("sqlite", terms, "OR") == '"foo" OR "bar"'
    assert search._fts_query("sqlite", [], "AND") == ""


def test_fts_query_postgres_shape():
    terms = ["foo", "bar"]
    assert search._fts_query("postgresql", terms, "AND") == "foo & bar"
    assert search._fts_query("postgresql", terms, "OR") == "foo | bar"
    assert search._fts_query("postgresql", [], "AND") == ""


def test_sanitize_fts_query_matches_sqlite_seam():
    # The legacy sqlite helper must produce exactly the dialect-seam output.
    assert search._sanitize_fts_query("alpha beta", "AND") == '"alpha" AND "beta"'


def test_run_pg_fts_sql_uses_tsvector_and_ts_rank():
    """The Postgres BM25 SQL targets search_vector / to_tsquery / ts_rank.

    We introspect the generated statement via a captured-execute stub rather
    than a live PG, so the shape is guarded even without a server.
    """
    captured = {}

    class _StubSession:
        def execute(self, sql, params):
            captured["sql"] = str(sql)
            captured["params"] = params

            class _R:
                def fetchall(self_inner):
                    return []

            return _R()

    out = search._run_pg_fts(_StubSession(), "foo & bar", "pattern", None, 10)
    assert out == []
    sql = captured["sql"].lower()
    assert "search_vector @@ to_tsquery('english'" in sql
    assert "ts_rank(m.search_vector" in sql
    assert "order by rank desc" in sql
    assert "m.type = :mtype" in sql
    assert captured["params"]["mtype"] == "pattern"


# ── backend selection ──


def test_configured_url_ignores_non_postgres(monkeypatch):
    monkeypatch.setattr(config.settings, "database_url", None)
    assert _configured_url() is None
    monkeypatch.setattr(config.settings, "database_url", "sqlite:///x.db")
    assert _configured_url() is None  # only postgresql switches backend


def test_configured_url_selects_postgres(monkeypatch):
    monkeypatch.setattr(
        config.settings, "database_url", "postgresql+psycopg://u@h/db"
    )
    assert _configured_url() == "postgresql+psycopg://u@h/db"


def _has_pg_driver() -> bool:
    for mod in ("psycopg", "psycopg2"):
        try:
            __import__(mod)
            return True
        except ImportError:
            continue
    return False


@pytest.mark.skipif(not _has_pg_driver(), reason="no psycopg driver installed")
def test_get_engine_builds_postgres_engine(monkeypatch):
    """A postgresql URL yields a pg-dialect engine (no connection needed)."""
    driver = "postgresql+psycopg" if _has_pg_driver() else "postgresql"
    monkeypatch.setattr(
        config.settings, "database_url", f"{driver}://u@localhost/db"
    )
    engine = get_engine()
    assert engine.dialect.name == "postgresql"


# ── concurrency is dialect-aware (BEGIN IMMEDIATE is SQLite-only) ──


def test_before_flush_bails_on_non_sqlite_bind(monkeypatch):
    """The write-lock upgrade must no-op on a Postgres bind (MVCC needs it not).

    Drive the ``before_flush`` hook against a session whose bind reports the
    postgresql dialect (a stub — no driver needed). It must return without
    issuing BEGIN IMMEDIATE, verified by the immediate counter staying flat.
    """
    concurrency.reset_retry_stats()

    class _Dialect:
        name = "postgresql"

    class _Engine:
        dialect = _Dialect()

        @property
        def engine(self):
            return self

    stub_engine = _Engine()

    class _Sess:
        new = [object()]
        dirty = []
        deleted = []

        def get_bind(self):
            return stub_engine

        def in_nested_transaction(self):
            return False

    concurrency._before_flush(_Sess(), None, None)
    assert concurrency.retry_stats()["begin_immediate"] == 0


# ── optional live Postgres round-trip ──

_PG_URL = os.environ.get("MEMEE_TEST_PG_URL")


@pytest.mark.skipif(not _PG_URL, reason="MEMEE_TEST_PG_URL not set")
def test_live_postgres_record_and_search(monkeypatch):
    monkeypatch.setattr(config.settings, "database_url", _PG_URL)
    from memee.storage.database import get_session
    from memee.storage.models import Brain, Memory

    engine = init_db(get_engine())
    assert engine.dialect.name == "postgresql"

    s = get_session(engine)
    try:
        assert s.get(Brain, "default") is not None
        m = Memory(
            type="pattern",
            title="postgres tsvector smoke",
            content="full text search over tsvector with ts_rank",
        )
        s.add(m)
        s.commit()
        assert m.brain_id == "default"

        hits = search.search_memories(s, "tsvector search")
        assert any(h["memory"].id == m.id for h in hits)
    finally:
        # Clean up so a re-run against the same DB stays deterministic.
        s.execute(text("DELETE FROM memories WHERE title = :t"),
                  {"t": "postgres tsvector smoke"})
        s.commit()
        s.close()
