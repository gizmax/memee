"""``memee brief --fast`` — the hook path must never load a model.

Measured on a real 42-memory brain: the UserPromptSubmit hook took ~7 s per
prompt, ~4.5 s of it loading Qwen3-Embedding and ~2 s importing torch just
to discover it, while the rows it surfaced were identical to BM25's. A
per-prompt hook cannot amortise a model load, so the hooks run lexical-only.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from memee.engine import router
from memee.storage.models import Memory


def _seed(session):
    for i in range(3):
        session.add(Memory(
            type="pattern",
            title=f"Retry flaky interview test {i} with a fixed seed",
            content="WHY: module-level random.seed makes the outcome depend on "
                    "test order. WHEN: any simulation test flips between runs.",
            tags=["testing", "pytest"],
            confidence_score=0.6,
            embedding=[0.1] * 8,   # the DB *has* vectors — fast must still skip them
        ))
    session.commit()


def test_fast_briefing_never_touches_embeddings_or_reranker(session, monkeypatch, tmp_path):
    _seed(session)

    def boom(*a, **k):  # pragma: no cover — reaching it is the failure
        raise AssertionError("embedding model was loaded on the fast path")

    import memee.engine.embeddings as emb
    import memee.engine.reranker as rr
    monkeypatch.setattr(emb, "embed_query", boom)
    monkeypatch.setattr(emb, "get_model", boom, raising=False)
    monkeypatch.setattr(rr.CrossEncoderReranker, "is_enabled", boom)

    out = router.smart_briefing(
        session, str(tmp_path), task="fix the failing interview test",
        token_budget=200, use_vectors=False,
    )
    assert "interview test" in out


def test_default_briefing_still_uses_vectors_when_present(session, monkeypatch, tmp_path):
    """The flag is opt-in: the human-facing default keeps hybrid search."""
    _seed(session)
    import memee.engine.search as search_mod

    calls = []
    real = search_mod.search_memories

    def spy(*a, **k):
        calls.append(k.get("use_vectors"))
        return real(*a, **k)

    # router imports search_memories inside smart_briefing, so patch the source
    monkeypatch.setattr(search_mod, "search_memories", spy)
    router.smart_briefing(session, str(tmp_path), task="fix the failing interview test",
                          token_budget=200)
    router.smart_briefing(session, str(tmp_path), task="fix the failing interview test",
                          token_budget=200, use_vectors=False)
    assert calls == [True, False]


def test_hooks_run_the_fast_path():
    from memee.hooks_config import memee_hook_definitions

    hooks = memee_hook_definitions()
    for event in ("SessionStart", "UserPromptSubmit"):
        cmd = hooks[event][0]["command"]
        assert "memee brief" in cmd or "memee-hook-brief" in cmd
        assert "--fast" in cmd, cmd


@pytest.mark.parametrize("via", ["flag", "env"])
def test_cli_fast_flag_and_env(session, monkeypatch, tmp_path, via):
    from memee import config
    from memee.cli import cli

    db_path = tmp_path / "fast.db"
    config.settings = config.Settings(db_path=db_path)
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    monkeypatch.delenv("MEMEE_QUIET", raising=False)
    seen = {}

    def fake(session, path, task="", token_budget=None, use_vectors=True, **_kw):
        seen["use_vectors"] = use_vectors
        return ""

    monkeypatch.setattr(router, "smart_briefing", fake)
    args = ["brief", "--project", str(tmp_path), "--task", "x", "--format", "compact"]
    if via == "flag":
        args.append("--fast")
    else:
        monkeypatch.setenv("MEMEE_BRIEF_FAST", "1")
    res = CliRunner().invoke(cli, args)
    assert res.exit_code == 0, res.output
    assert seen["use_vectors"] is False
