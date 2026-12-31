"""Embedding engine tests for the Qwen3-Embedding / MRL default.

Everything here runs OFFLINE with a *mocked* ``SentenceTransformer`` — no
model is ever downloaded or loaded. The mock returns a deterministic vector so
we can assert:

  * MRL truncation (slice to ``embed_dim`` + L2 renormalise),
  * query vs document routing (``prompt_name="query"`` passed only for the
    query path, and only when the model advertises a ``query`` prompt),
  * config override of model id and dimension,
  * graceful degradation when the model can't be loaded (search stays
    BM25-only, nothing crashes),
  * ``memee embed --rebuild`` regenerating every embedding.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

import memee.engine.embeddings as emb


# ── Fakes ──────────────────────────────────────────────────────────────


class FakeST:
    """Stand-in for sentence_transformers.SentenceTransformer.

    ``encode`` records the ``prompt_name`` it was called with so routing can be
    asserted, and returns a deterministic (native ``dim``) vector that differs
    between the query and document prompt so we can tell the modes apart.
    """

    last_instance: "FakeST | None" = None

    def __init__(self, name, prompts=None, dim=1024):
        self.name = name
        # Default mimics Qwen3-Embedding's ST config: a query instruct prompt
        # and an (empty) document prompt.
        self.prompts = (
            {"query": "Instruct: ...\nQuery:", "document": ""}
            if prompts is None
            else prompts
        )
        self._dim = dim
        self.calls: list[dict] = []
        FakeST.last_instance = self

    def _one(self, prompt_name, normalize):
        base = np.arange(1, self._dim + 1, dtype=np.float32)
        if prompt_name == "query":
            base = base + 1000.0  # make query vectors clearly different
        if normalize:
            base = base / np.linalg.norm(base)
        return base

    def encode(self, text, normalize_embeddings=False, batch_size=None, prompt_name=None):
        self.calls.append(
            {"prompt_name": prompt_name, "batch": isinstance(text, list)}
        )
        if isinstance(text, list):
            return np.stack([self._one(prompt_name, normalize_embeddings) for _ in text])
        return self._one(prompt_name, normalize_embeddings)


@pytest.fixture(autouse=True)
def _reset_embeddings_singleton(monkeypatch):
    """Reset the module-level model cache before each test (restored after)."""
    monkeypatch.setattr(emb, "_model", None)
    monkeypatch.setattr(emb, "_model_name", None)
    monkeypatch.setattr(emb, "_model_has_query_prompt", False)
    monkeypatch.setattr(emb, "_model_load_failed", False)
    yield


def _install_fake(monkeypatch, *, prompts=None, dim=1024):
    """Point the (lazy) SentenceTransformer import at FakeST."""
    def factory(name, **_load_kwargs):
        return FakeST(name, prompts=prompts, dim=dim)

    monkeypatch.setattr("sentence_transformers.SentenceTransformer", factory)


# ── MRL truncation ─────────────────────────────────────────────────────


def test_mrl_truncates_and_renormalises(monkeypatch):
    monkeypatch.setenv("MEMEE_EMBED_MODEL", "fake/qwen")
    monkeypatch.setenv("MEMEE_EMBED_DIM", "256")
    _install_fake(monkeypatch, dim=1024)

    vec = emb.embed_document("hello world")

    assert len(vec) == 256, "MRL must slice a 1024-dim vector to embed_dim"
    assert math.isclose(sum(x * x for x in vec) ** 0.5, 1.0, abs_tol=1e-5), (
        "sliced vector must be L2-renormalised"
    )


def test_mrl_no_truncation_when_dim_ge_native(monkeypatch):
    monkeypatch.setenv("MEMEE_EMBED_MODEL", "fake/small")
    monkeypatch.setenv("MEMEE_EMBED_DIM", "1024")  # == native
    _install_fake(monkeypatch, dim=1024)

    vec = emb.embed_document("hello world")
    assert len(vec) == 1024, "no slice when embed_dim >= native dim"


def test_mrl_custom_dim(monkeypatch):
    monkeypatch.setenv("MEMEE_EMBED_MODEL", "fake/qwen")
    monkeypatch.setenv("MEMEE_EMBED_DIM", "128")
    _install_fake(monkeypatch, dim=1024)

    vec = emb.embed_document("hello world")
    assert len(vec) == 128


# ── query vs document routing ──────────────────────────────────────────


def test_query_uses_query_prompt_on_qwen_like(monkeypatch):
    monkeypatch.setenv("MEMEE_EMBED_MODEL", "fake/qwen")
    monkeypatch.setenv("MEMEE_EMBED_DIM", "256")
    _install_fake(monkeypatch, dim=1024)  # has a "query" prompt

    q = emb.embed_query("how to write tests")
    d = emb.embed_document("how to write tests")

    inst = FakeST.last_instance
    prompt_names = [c["prompt_name"] for c in inst.calls]
    assert "query" in prompt_names, "query path must pass prompt_name='query'"
    assert prompt_names.count(None) >= 1, "document path must pass no prompt_name"
    # And the two modes must produce different vectors.
    assert q != d


def test_query_falls_back_when_no_query_prompt(monkeypatch):
    """A MiniLM-like model has no 'query' prompt → query path must NOT pass
    prompt_name (that would raise), it silently uses a plain encode."""
    monkeypatch.setenv("MEMEE_EMBED_MODEL", "fake/minilm")
    monkeypatch.setenv("MEMEE_EMBED_DIM", "384")
    _install_fake(monkeypatch, prompts={}, dim=384)  # no query prompt

    emb.embed_query("how to write tests")

    inst = FakeST.last_instance
    assert all(c["prompt_name"] is None for c in inst.calls), (
        "no prompt_name may be passed to a model without a 'query' prompt"
    )


def test_embed_text_defaults_to_document_mode(monkeypatch):
    monkeypatch.setenv("MEMEE_EMBED_MODEL", "fake/qwen")
    monkeypatch.setenv("MEMEE_EMBED_DIM", "256")
    _install_fake(monkeypatch, dim=1024)

    emb.embed_text("stored memory body")  # back-compat path
    inst = FakeST.last_instance
    assert inst.calls[-1]["prompt_name"] is None, "embed_text is document mode"


def test_batch_query_routing(monkeypatch):
    monkeypatch.setenv("MEMEE_EMBED_MODEL", "fake/qwen")
    monkeypatch.setenv("MEMEE_EMBED_DIM", "256")
    _install_fake(monkeypatch, dim=1024)

    out = emb.embed_texts(["a", "b"], is_query=True)
    assert len(out) == 2 and all(len(v) == 256 for v in out)
    inst = FakeST.last_instance
    assert inst.calls[-1] == {"prompt_name": "query", "batch": True}


# ── config override of the model id ────────────────────────────────────


def test_model_id_from_config(monkeypatch):
    seen = {}

    def factory(name, **_load_kwargs):
        seen["name"] = name
        return FakeST(name)

    monkeypatch.setenv("MEMEE_EMBED_MODEL", "some/custom-embedder")
    monkeypatch.setattr("sentence_transformers.SentenceTransformer", factory)

    emb.get_model()
    assert seen["name"] == "some/custom-embedder"


# ── graceful degradation ───────────────────────────────────────────────


def test_load_failure_degrades_to_empty(monkeypatch):
    monkeypatch.setenv("MEMEE_EMBED_MODEL", "broken/model")

    def boom(name, **_load_kwargs):
        raise RuntimeError("no such model in offline cache")

    monkeypatch.setattr("sentence_transformers.SentenceTransformer", boom)

    assert emb.get_model() is None
    assert emb.embed_query("x") == []
    assert emb.embed_document("x") == []
    assert emb.embed_text("x") == []
    assert emb.embed_texts(["x", "y"]) == [[], []]


def test_search_survives_missing_model(monkeypatch, session):
    """With the embedding model unavailable, the vector path returns nothing and
    search degrades to BM25 instead of crashing."""
    from memee.engine import search

    monkeypatch.setenv("MEMEE_EMBED_MODEL", "broken/model")
    monkeypatch.setattr(
        "sentence_transformers.SentenceTransformer",
        lambda name, **_kw: (_ for _ in ()).throw(RuntimeError("offline")),
    )

    # Direct vector-path call: empty query embedding → {} (no crash).
    assert search._vector_rerank(session, "anything", ["nonexistent-id"]) == {}

    # And a full hybrid search over an empty corpus stays quiet.
    results = search.search_memories(session, "anything", use_vectors=True)
    assert results == []


# ── memee embed --rebuild ──────────────────────────────────────────────


def test_embed_rebuild_regenerates_all(monkeypatch, db_engine, session):
    import os
    from pathlib import Path

    from click.testing import CliRunner

    from memee import config
    from memee.cli import cli
    from memee.storage.database import get_session
    from memee.storage.models import Memory, MemoryType

    # The CLI resolves its DB from config.settings.db_path; point it at the
    # per-test fixture DB the `session` fixture is writing to.
    monkeypatch.setattr(config.settings, "db_path", Path(os.environ["MEMEE_DB_PATH"]))

    # Two memories carrying *old* 384-dim vectors.
    m1 = Memory(
        type=MemoryType.PATTERN.value,
        title="Old vector one",
        content="body one",
        tags=["x"],
        embedding=[0.1] * 384,
    )
    m2 = Memory(
        type=MemoryType.PATTERN.value,
        title="Old vector two",
        content="body two",
        tags=["y"],
        embedding=[0.2] * 384,
    )
    session.add_all([m1, m2])
    session.commit()
    ids = [m1.id, m2.id]

    # Mock the embedder so no model loads: every memory re-embeds to a fixed
    # 256-dim vector.
    new_vec = [0.5] * 256
    monkeypatch.setattr(emb, "embed_memory_text", lambda *a, **k: list(new_vec))

    result = CliRunner().invoke(cli, ["embed", "--rebuild"])
    assert result.exit_code == 0, result.output
    assert "Rebuilt embeddings for 2" in result.output

    # Read back through a fresh session on the same engine.
    check = get_session(db_engine)
    try:
        for mid in ids:
            row = check.query(Memory).filter(Memory.id == mid).first()
            assert row.embedding == new_vec, "every row must be re-embedded to 256-dim"
    finally:
        check.close()


def test_embed_rebuild_aborts_when_model_unavailable(monkeypatch, db_engine, session):
    """If the model can't produce a vector, --rebuild must NOT wipe existing
    embeddings with empty lists."""
    import os
    from pathlib import Path

    from click.testing import CliRunner

    from memee import config
    from memee.cli import cli
    from memee.storage.database import get_session
    from memee.storage.models import Memory, MemoryType

    monkeypatch.setattr(config.settings, "db_path", Path(os.environ["MEMEE_DB_PATH"]))

    m = Memory(
        type=MemoryType.PATTERN.value,
        title="Keep my vector",
        content="body",
        tags=["x"],
        embedding=[0.3] * 384,
    )
    session.add(m)
    session.commit()
    mid = m.id

    # Probe returns empty → model unavailable.
    monkeypatch.setattr(emb, "embed_memory_text", lambda *a, **k: [])

    result = CliRunner().invoke(cli, ["embed", "--rebuild"])
    assert result.exit_code == 0, result.output
    assert "could not be loaded" in result.output

    check = get_session(db_engine)
    try:
        row = check.query(Memory).filter(Memory.id == mid).first()
        assert row.embedding == [0.3] * 384, "existing vectors must be preserved"
    finally:
        check.close()
