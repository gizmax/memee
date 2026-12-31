"""Tests for the write-time embedding gate (embeddings.write_time_embedding_ok).

Long-lived servers (``memee serve``, ``memee api``) can afford to load the
embedding model on a write — the model loads once and every later write/
search reuses it. A one-shot CLI call (``memee record``, a hook, ``memee
interview``) cannot: it would pay the full model-load cost synchronously on
every single invocation. These tests cover the gate itself and its wiring
into ``memee record``.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

import memee.engine.embeddings as emb
from memee.cli import cli


@pytest.fixture(autouse=True)
def _reset_write_time_flag(monkeypatch):
    monkeypatch.setattr(emb, "_write_time_embedding_enabled", False)
    monkeypatch.setattr(emb, "_model", None)
    monkeypatch.delenv("MEMEE_EMBED_AT_WRITE", raising=False)
    yield


def _patch_db(tmp_path):
    db_path = tmp_path / "test.db"
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    return db_path


class TestWriteTimeEmbeddingOk:
    def test_default_is_false(self):
        assert emb.write_time_embedding_ok() is False

    def test_enable_disable(self):
        emb.enable_write_time_embedding()
        assert emb.write_time_embedding_ok() is True
        emb.disable_write_time_embedding()
        assert emb.write_time_embedding_ok() is False

    def test_env_override_true(self, monkeypatch):
        monkeypatch.setenv("MEMEE_EMBED_AT_WRITE", "1")
        assert emb.write_time_embedding_ok() is True

    def test_env_override_false_wins_over_enabled_flag(self, monkeypatch):
        emb.enable_write_time_embedding()
        monkeypatch.setenv("MEMEE_EMBED_AT_WRITE", "0")
        assert emb.write_time_embedding_ok() is False

    def test_already_warm_model_counts_as_ok(self, monkeypatch):
        monkeypatch.setattr(emb, "_model", object())
        assert emb.write_time_embedding_ok() is True


class TestCliRecordRespectsGate:
    def test_record_skips_embedding_by_default(self, tmp_path, monkeypatch):
        """A short-lived `memee record` call must not load the model."""
        _patch_db(tmp_path)
        called = {"n": 0}

        def fake_embed(title, content, tags=None):
            called["n"] += 1
            return [0.1, 0.2, 0.3]

        monkeypatch.setattr("memee.engine.embeddings.embed_memory_text", fake_embed)

        runner = CliRunner()
        runner.invoke(cli, ["init"])
        result = runner.invoke(
            cli,
            ["record", "pattern", "Use timeout on outbound HTTP calls",
             "-t", "python,http",
             "-c", "Always pass a timeout to requests.get to avoid hangs."],
        )
        assert result.exit_code == 0
        assert called["n"] == 0

        from memee.storage.database import get_session, get_engine
        from memee.storage.models import Memory

        session = get_session(get_engine())
        mem = session.query(Memory).first()
        assert mem is not None
        assert mem.embedding is None

    def test_record_embeds_when_write_time_embedding_enabled(self, tmp_path, monkeypatch):
        _patch_db(tmp_path)
        monkeypatch.setenv("MEMEE_EMBED_AT_WRITE", "1")

        def fake_embed(title, content, tags=None):
            return [0.4, 0.5, 0.6]

        monkeypatch.setattr("memee.engine.embeddings.embed_memory_text", fake_embed)

        runner = CliRunner()
        runner.invoke(cli, ["init"])
        result = runner.invoke(
            cli,
            ["record", "pattern", "Use timeout on outbound HTTP calls too",
             "-t", "python,http",
             "-c", "Always pass a timeout to requests.get to avoid hangs, always."],
        )
        assert result.exit_code == 0

        from memee.storage.database import get_session, get_engine
        from memee.storage.models import Memory

        session = get_session(get_engine())
        mem = session.query(Memory).filter(
            Memory.title == "Use timeout on outbound HTTP calls too"
        ).first()
        assert mem is not None
        assert mem.embedding == [0.4, 0.5, 0.6]
