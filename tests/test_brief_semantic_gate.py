"""Per-prompt semantic relevance gate.

When the prompt can be embedded (the running server), a task-routed memory
must also clear a cosine floor against its stored embedding; a lexical match
alone no longer gets in, and a memory without an embedding is not shown
per-prompt. The explicit paths (no ``per_prompt``) and the --fast hook path
(no vectors) are unchanged. Vectors here are hand-made 4-d unit vectors;
``embed_query`` is patched, so no model is ever loaded.
"""

from __future__ import annotations

import math

import pytest

from memee.engine import router
from memee.engine import search as search_mod
from memee.storage.models import (
    MaturityLevel,
    Memory,
    MemoryType,
    Organization,
    Project,
    ProjectMemory,
)

Q = [1.0, 0.0, 0.0, 0.0]
PROMPT = "postgres connection pooling timeout"


def _vec(cos: float) -> list[float]:
    """Unit vector at cosine ``cos`` from ``Q``."""
    return [cos, math.sqrt(max(0.0, 1 - cos * cos)), 0.0, 0.0]


@pytest.fixture
def env(session, tmp_path, monkeypatch):
    for var in ("MEMEE_BRIEF_SEMANTIC_MIN", "MEMEE_BRIEF_SEMANTIC_FOREIGN_MIN",
                "MEMEE_BRIEF_PROMPT_GATE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MEMEE_RERANK", "0")
    monkeypatch.setenv("MEMEE_TELEMETRY", "0")
    monkeypatch.setattr("memee.engine.embeddings.embed_query", lambda text: list(Q))
    search_mod._invalidate_embedding_cache()
    yield {"session": session, "project": str(tmp_path / "home-proj")}
    search_mod._invalidate_embedding_cache()


def _add(session, title, emb, *, type_=MemoryType.PATTERN.value, project=None):
    m = Memory(
        type=type_, title=title,
        content=f"{title}. Use it when postgres connection pooling misbehaves.",
        tags=["postgres", "pooling"], confidence_score=0.8,
        maturity=MaturityLevel.VALIDATED.value, embedding=emb,
    )
    session.add(m)
    session.flush()
    if project is not None:
        session.add(ProjectMemory(project_id=project.id, memory_id=m.id))
    session.commit()
    search_mod._invalidate_embedding_cache()
    return m


def _brief(env, **kw):
    kw.setdefault("per_prompt", True)
    kw.setdefault("use_vectors", True)
    return router.smart_briefing(
        env["session"], env["project"], task=PROMPT, token_budget=600, **kw
    )


def test_default_floor_is_positive():
    assert router.DEFAULT_SEMANTIC_MIN > 0


def test_lexical_match_needs_the_semantic_floor_too(env, monkeypatch):
    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0.5")
    s = env["session"]
    _add(s, "Postgres connection pooling needs a pool timeout", _vec(0.8))
    _add(s, "Postgres connection pooling for the analytics warehouse", _vec(0.1))
    _add(s, "Postgres connection pooling without any vector", None)
    out = _brief(env)
    assert "needs a pool timeout" in out
    assert "analytics warehouse" not in out
    assert "without any vector" not in out


def test_nothing_clears_the_floor_means_no_layer1_at_all(env, monkeypatch):
    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0.9")
    _add(env["session"], "Postgres connection pooling needs a pool timeout", _vec(0.8))
    out = _brief(env)
    assert "pool timeout" not in out
    assert "For \"" not in out


def test_warnings_obey_the_floor(env, monkeypatch):
    from memee.storage.models import AntiPattern

    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0.5")
    s = env["session"]
    low = _add(s, "Postgres connection pooling leak in the old driver", _vec(0.2),
               type_=MemoryType.ANTI_PATTERN.value)
    high = _add(s, "Postgres connection pooling exhausts without timeout", _vec(0.7),
                type_=MemoryType.ANTI_PATTERN.value)
    for m in (low, high):
        s.add(AntiPattern(memory_id=m.id, severity="medium", trigger="pooling",
                          consequence="hangs"))
    s.commit()
    out = _brief(env)
    assert "exhausts without timeout" in out
    assert "old driver" not in out


def test_foreign_memory_needs_a_higher_floor(env, monkeypatch):
    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0.5")
    s = env["session"]
    org = s.query(Organization).first()
    other = Project(organization_id=org.id, name="OtherApp", path="/elsewhere/OtherApp")
    s.add(other)
    s.commit()
    _add(s, "Postgres connection pooling in OtherApp workers", _vec(0.52), project=other)
    _add(s, "Postgres connection pooling with pgbouncer", _vec(0.52))
    out = _brief(env)
    assert "pgbouncer" in out
    assert "OtherApp workers" not in out
    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_FOREIGN_MIN", "0.5")
    assert "OtherApp workers" in _brief(env)


def test_semantic_similarity_alone_is_not_a_way_in(env, monkeypatch):
    """Close in vector space, no lexical evidence: still not routed."""
    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0.5")
    s = env["session"]
    m = Memory(type=MemoryType.PATTERN.value, title="Blur street names in screenshots",
               content="Mask addresses before publishing app screenshots.", tags=["privacy"],
               confidence_score=0.9, maturity=MaturityLevel.VALIDATED.value, embedding=_vec(0.95))
    s.add(m)
    s.commit()
    search_mod._invalidate_embedding_cache()
    assert "Blur street names" not in _brief(env)


def test_zero_floor_restores_the_lexical_gate(env, monkeypatch):
    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0")
    _add(env["session"], "Postgres connection pooling for the analytics warehouse", _vec(0.1))
    assert "analytics warehouse" in _brief(env)


def test_explicit_paths_are_unchanged(env, monkeypatch):
    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0.5")
    _add(env["session"], "Postgres connection pooling for the analytics warehouse", _vec(0.1))
    # get_briefing / `memee brief --task`: no per_prompt.
    assert "analytics warehouse" in _brief(env, per_prompt=False)


def test_fast_hook_path_is_unchanged(env, monkeypatch):
    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0.5")
    called = []
    monkeypatch.setattr(router, "_prompt_vector", lambda t: called.append(t) or list(Q))
    _add(env["session"], "Postgres connection pooling for the analytics warehouse", _vec(0.1))
    assert "analytics warehouse" in _brief(env, use_vectors=False)
    assert called == []  # never embeds the prompt on the --fast path


def test_model_unavailable_falls_back_to_the_lexical_gate(env, monkeypatch):
    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0.5")
    monkeypatch.setattr("memee.engine.embeddings.embed_query", lambda text: [])
    _add(env["session"], "Postgres connection pooling for the analytics warehouse", _vec(0.1))
    assert "analytics warehouse" in _brief(env)


def test_dimension_mismatch_is_not_vouched_for(env, monkeypatch):
    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0.1")
    _add(env["session"], "Postgres connection pooling needs a pool timeout", [1.0, 0.0])
    assert "pool timeout" not in _brief(env)


def test_similarity_helper():
    m = Memory(title="t", content="c", embedding=_vec(0.6))
    assert router._memory_similarity(Q, m) == pytest.approx(0.6)
    assert router._memory_similarity(Q, Memory(title="t", content="c")) is None
    assert router._memory_similarity(Q, Memory(title="t", content="c", embedding="[1,0,0,0]")) == pytest.approx(1.0)


def test_cross_encoder_decides_instead_of_the_cosine_floor(env, monkeypatch):
    """With a rerank model configured the cross-encoder score gates L1: a
    low-cosine memory it rates relevant gets in, a high-cosine one it rates
    irrelevant does not; an unloadable model leaves the cosine floor in charge."""
    from memee.engine import brief_rerank

    class Fake:
        def predict(self, pairs, **kw):
            return [0.4 if "pool timeout" in pairs[0][1] else 0.0001]

    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0.5")
    monkeypatch.setenv("MEMEE_BRIEF_RERANK_MODEL", "some/model")
    monkeypatch.setenv("MEMEE_BRIEF_RERANK_MIN", "0.01")
    s = env["session"]
    _add(s, "Postgres connection pooling needs a pool timeout", _vec(0.2))
    _add(s, "Postgres connection pooling for the analytics warehouse", _vec(0.9))
    _add(s, "Postgres connection pooling without any vector", None)

    monkeypatch.setattr(brief_rerank, "_load", lambda n: Fake())
    out = _brief(env)
    assert "needs a pool timeout" in out
    assert "analytics warehouse" not in out
    assert "without any vector" not in out

    monkeypatch.setattr(brief_rerank, "_load", lambda n: None)
    out = _brief(env)
    assert "needs a pool timeout" not in out
    assert "analytics warehouse" in out
