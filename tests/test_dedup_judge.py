"""Tests for engine.dedup_judge: the LLM judge over the semantic-dedup grey
band, for both memories and profile facts.

Mirrors test_dream_semantic_merge.py's approach: hand-crafted unit-norm
embeddings so cosine similarity is exact and no sentence-transformers model
needs to load. The LLM call itself is monkeypatched at
``memee.engine.llm_extract.chat_completion`` / ``health_check`` — the same
seam ``llm_extract``'s own tests and ``test_decompose.py`` use — so no test
ever touches a real endpoint.
"""

from __future__ import annotations

import math

import pytest

from memee.engine.dedup_judge import (
    JUDGE_HIGH_DEFAULT,
    JUDGE_LOW_DEFAULT,
    cache_verdict,
    endpoint_reachable,
    find_grey_band_memory_pairs,
    find_grey_band_profile_pairs,
    get_cached_verdict,
    judge_high_threshold,
    judge_low_threshold,
    judge_pair,
    run_memory_dedup_judge,
    run_profile_dedup_judge,
)
from memee.storage.models import MaturityLevel, Memory, MemoryType, ProfileFact

pytest.importorskip("numpy")


def _vec(*, near: list[float], dim: int = 256, jitter: float = 0.0) -> list[float]:
    base = list(near) + [0.0] * (dim - len(near))
    if jitter:
        for i in range(len(near), dim):
            base[i] = jitter * ((i % 7) - 3) / 7.0
    norm = math.sqrt(sum(x * x for x in base))
    return [x / norm for x in base]


def _mk_memory(session, *, title, content, tags, embedding,
                mtype=MemoryType.LESSON.value, confidence=0.6):
    m = Memory(
        type=mtype, title=title, content=content, tags=tags,
        maturity=MaturityLevel.VALIDATED.value, confidence_score=confidence,
        source_type="human", embedding=embedding,
    )
    session.add(m)
    session.flush()
    session.commit()
    return m


class _FakeReply:
    """Builds a chat_completion-shaped string reply."""

    @staticmethod
    def same():
        return '{"same": true}'

    @staticmethod
    def different():
        return '{"same": false}'


# ── thresholds ──────────────────────────────────────────────────────────────


def test_default_thresholds():
    assert judge_low_threshold() == JUDGE_LOW_DEFAULT == 0.70
    assert judge_high_threshold() == JUDGE_HIGH_DEFAULT == 0.92


def test_threshold_env_overrides(monkeypatch):
    monkeypatch.setenv("MEMEE_DEDUP_JUDGE_LOW", "0.6")
    monkeypatch.setenv("MEMEE_DEDUP_JUDGE_HIGH", "0.8")
    assert judge_low_threshold() == 0.6
    assert judge_high_threshold() == 0.8


def test_threshold_env_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("MEMEE_DEDUP_JUDGE_LOW", "not-a-float")
    assert judge_low_threshold() == JUDGE_LOW_DEFAULT
    monkeypatch.setenv("MEMEE_DEDUP_JUDGE_HIGH", "5")
    assert judge_high_threshold() == JUDGE_HIGH_DEFAULT


# ── judge_pair: never crashes, tolerant parsing ─────────────────────────────


class TestJudgePair:
    def test_same_verdict(self, monkeypatch):
        monkeypatch.setattr(
            "memee.engine.llm_extract.chat_completion",
            lambda *a, **k: _FakeReply.same(),
        )
        assert judge_pair("Text A", "Text B") is True

    def test_different_verdict(self, monkeypatch):
        monkeypatch.setattr(
            "memee.engine.llm_extract.chat_completion",
            lambda *a, **k: _FakeReply.different(),
        )
        assert judge_pair("Text A", "Text B") is False

    def test_thinking_model_prose_wrapper_is_parsed(self, monkeypatch):
        monkeypatch.setattr(
            "memee.engine.llm_extract.chat_completion",
            lambda *a, **k: 'Let me think... these look related.\n{"same": true}',
        )
        assert judge_pair("Text A", "Text B") is True

    def test_endpoint_failure_returns_none_never_raises(self, monkeypatch):
        from memee.engine.llm_extract import LLMError

        def boom(*a, **k):
            raise LLMError("connection reset")

        monkeypatch.setattr("memee.engine.llm_extract.chat_completion", boom)
        assert judge_pair("Text A", "Text B") is None

    def test_unparseable_reply_returns_none(self, monkeypatch):
        monkeypatch.setattr(
            "memee.engine.llm_extract.chat_completion", lambda *a, **k: "not json at all"
        )
        assert judge_pair("Text A", "Text B") is None

    def test_unexpected_exception_returns_none(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr("memee.engine.llm_extract.chat_completion", boom)
        assert judge_pair("Text A", "Text B") is None


def test_endpoint_reachable_wraps_health_check(monkeypatch):
    monkeypatch.setattr("memee.engine.llm_extract.health_check", lambda **k: True)
    assert endpoint_reachable() is True
    monkeypatch.setattr("memee.engine.llm_extract.health_check", lambda **k: False)
    assert endpoint_reachable() is False


# ── verdict cache ────────────────────────────────────────────────────────────


class TestVerdictCache:
    def test_round_trip(self, session):
        assert get_cached_verdict(session, "memory", "a", "b") is None
        cache_verdict(session, "memory", "a", "b", "different", 0.8)
        assert get_cached_verdict(session, "memory", "a", "b") == "different"

    def test_pair_order_independent(self, session):
        cache_verdict(session, "memory", "id-2", "id-1", "same", 0.75)
        assert get_cached_verdict(session, "memory", "id-1", "id-2") == "same"

    def test_kind_isolated(self, session):
        cache_verdict(session, "profile", "a", "b", "different", 0.8)
        assert get_cached_verdict(session, "memory", "a", "b") is None

    def test_overwrite_updates_existing_row(self, session):
        cache_verdict(session, "memory", "a", "b", "different", 0.8)
        cache_verdict(session, "memory", "a", "b", "same", 0.85)
        assert get_cached_verdict(session, "memory", "a", "b") == "same"


# ── memory grey-band pair finding ───────────────────────────────────────────


class TestFindGreyBandMemoryPairs:
    def test_pair_in_band_with_tag_overlap_is_found(self, session):
        # cosine ~0.80 between the two — inside the default [0.70, 0.92) band.
        a = _mk_memory(
            session, title="Godot UI window resize does not verify compact layout",
            content="Resizing window alone does not check content scale.",
            tags=["godot", "ui", "qa"],
            embedding=_vec(near=[1.0, 0.0, 0.0]),
        )
        b = _mk_memory(
            session, title="Godot compact screenshot must change logical size",
            content="Must also update content_scale_size, not just window size.",
            tags=["godot", "screenshot", "qa"],
            embedding=_vec(near=[0.8, 0.6, 0.0]),
        )
        pairs = find_grey_band_memory_pairs(session)
        ids = {(p["a"].id, p["b"].id) for p in pairs} | {(p["b"].id, p["a"].id) for p in pairs}
        assert (a.id, b.id) in ids
        p = next(p for p in pairs if {p["a"].id, p["b"].id} == {a.id, b.id})
        assert JUDGE_LOW_DEFAULT <= p["cosine"] < JUDGE_HIGH_DEFAULT
        assert p["cached"] is None

    def test_pair_without_tag_or_project_overlap_is_skipped(self, session):
        _mk_memory(
            session, title="First unrelated memory about topic one",
            content="Body one.", tags=["alpha"],
            embedding=_vec(near=[1.0, 0.0, 0.0]),
        )
        _mk_memory(
            session, title="Second unrelated memory about topic two",
            content="Body two.", tags=["beta"],
            embedding=_vec(near=[0.8, 0.6, 0.0]),
        )
        pairs = find_grey_band_memory_pairs(session)
        assert pairs == []

    def test_pair_above_high_threshold_is_skipped(self, session):
        _mk_memory(
            session, title="Near duplicate A", content="Body A.", tags=["x"],
            embedding=_vec(near=[1.0, 0.0, 0.0]),
        )
        _mk_memory(
            session, title="Near duplicate B", content="Body B.", tags=["x"],
            embedding=_vec(near=[0.999, 0.045, 0.0]),  # cosine ~0.999, >= 0.92
        )
        pairs = find_grey_band_memory_pairs(session)
        assert pairs == []

    def test_pair_below_low_threshold_is_skipped(self, session):
        _mk_memory(
            session, title="Far apart A", content="Body A.", tags=["x"],
            embedding=_vec(near=[1.0, 0.0, 0.0]),
        )
        _mk_memory(
            session, title="Far apart B", content="Body B.", tags=["x"],
            embedding=_vec(near=[0.5, 0.866, 0.0]),  # cosine 0.5
        )
        pairs = find_grey_band_memory_pairs(session)
        assert pairs == []

    def test_cached_different_pair_is_excluded(self, session):
        a = _mk_memory(
            session, title="Cached A", content="Body A.", tags=["x"],
            embedding=_vec(near=[1.0, 0.0, 0.0]),
        )
        b = _mk_memory(
            session, title="Cached B", content="Body B.", tags=["x"],
            embedding=_vec(near=[0.8, 0.6, 0.0]),
        )
        cache_verdict(session, "memory", a.id, b.id, "different", 0.8)
        pairs = find_grey_band_memory_pairs(session)
        assert pairs == []

    def test_cached_same_pair_is_kept(self, session):
        a = _mk_memory(
            session, title="Cached same A", content="Body A.", tags=["x"],
            embedding=_vec(near=[1.0, 0.0, 0.0]),
        )
        b = _mk_memory(
            session, title="Cached same B", content="Body B.", tags=["x"],
            embedding=_vec(near=[0.8, 0.6, 0.0]),
        )
        cache_verdict(session, "memory", a.id, b.id, "same", 0.8)
        pairs = find_grey_band_memory_pairs(session)
        assert len(pairs) == 1
        assert pairs[0]["cached"] == "same"


# ── run_memory_dedup_judge ───────────────────────────────────────────────────


class TestRunMemoryDedupJudge:
    def _seed_pair(self, session, confidence_a=0.6, confidence_b=0.6):
        a = _mk_memory(
            session, title="Godot UI window resize does not verify compact layout",
            content="Resizing window alone does not check content scale.",
            tags=["godot", "ui", "qa"], embedding=_vec(near=[1.0, 0.0, 0.0]),
            confidence=confidence_a,
        )
        b = _mk_memory(
            session, title="Godot compact screenshot must change logical size",
            content="Must also update content_scale_size, not just window size.",
            tags=["godot", "screenshot", "qa"], embedding=_vec(near=[0.8, 0.6, 0.0]),
            confidence=confidence_b,
        )
        return a, b

    def test_dry_run_does_not_merge(self, session, monkeypatch):
        a, b = self._seed_pair(session)
        monkeypatch.setattr(
            "memee.engine.llm_extract.health_check", lambda **k: True
        )
        monkeypatch.setattr(
            "memee.engine.llm_extract.chat_completion", lambda *a2, **k: _FakeReply.same()
        )
        stats = run_memory_dedup_judge(session, apply=False)
        assert stats["candidates"] == 1
        assert stats["judged"] == 1
        assert stats["same"] == 1
        assert stats["merged"] == 0
        # nothing actually deprecated
        session.refresh(a)
        session.refresh(b)
        assert a.maturity != MaturityLevel.DEPRECATED.value
        assert b.maturity != MaturityLevel.DEPRECATED.value

    def test_apply_merges_same_verdict_keeping_higher_confidence(self, session, monkeypatch):
        a, b = self._seed_pair(session, confidence_a=0.9, confidence_b=0.3)
        monkeypatch.setattr(
            "memee.engine.llm_extract.health_check", lambda **k: True
        )
        monkeypatch.setattr(
            "memee.engine.llm_extract.chat_completion", lambda *a2, **k: _FakeReply.same()
        )
        stats = run_memory_dedup_judge(session, apply=True)
        assert stats["merged"] == 1
        session.refresh(a)
        session.refresh(b)
        # higher-confidence 'a' wins, lower-confidence 'b' is folded + deprecated
        assert a.maturity != MaturityLevel.DEPRECATED.value
        assert b.maturity == MaturityLevel.DEPRECATED.value
        assert "Also:" in a.content or "##" in a.content

    def test_different_verdict_is_cached_and_not_merged(self, session, monkeypatch):
        a, b = self._seed_pair(session)
        monkeypatch.setattr(
            "memee.engine.llm_extract.health_check", lambda **k: True
        )
        monkeypatch.setattr(
            "memee.engine.llm_extract.chat_completion",
            lambda *a2, **k: _FakeReply.different(),
        )
        stats = run_memory_dedup_judge(session, apply=True)
        assert stats["different"] == 1
        assert stats["merged"] == 0
        assert get_cached_verdict(session, "memory", a.id, b.id) == "different"

        # A second run must not re-ask the LLM for this pair.
        called = {"n": 0}

        def fail_if_called(*a2, **k):
            called["n"] += 1
            raise AssertionError("should not be called — verdict is cached")

        monkeypatch.setattr("memee.engine.llm_extract.chat_completion", fail_if_called)
        stats2 = run_memory_dedup_judge(session, apply=True)
        assert stats2["candidates"] == 0
        assert called["n"] == 0

    def test_unreachable_endpoint_degrades_gracefully(self, session, monkeypatch):
        self._seed_pair(session)
        monkeypatch.setattr(
            "memee.engine.llm_extract.health_check", lambda **k: False
        )

        def fail_if_called(*a2, **k):
            raise AssertionError("should not be called — endpoint is down")

        monkeypatch.setattr("memee.engine.llm_extract.chat_completion", fail_if_called)
        stats = run_memory_dedup_judge(session, apply=True)
        assert stats["endpoint_unreachable"] is True
        assert stats["judged"] == 0
        assert stats["merged"] == 0

    def test_no_candidates_short_circuits_without_reachability_probe(self, session, monkeypatch):
        probed = {"n": 0}

        def track(**k):
            probed["n"] += 1
            return True

        monkeypatch.setattr("memee.engine.llm_extract.health_check", track)
        stats = run_memory_dedup_judge(session, apply=True)
        assert stats["candidates"] == 0
        assert probed["n"] == 0


# ── profile grey band ────────────────────────────────────────────────────────


def _mk_fact(session, *, topic, content, pinned=False):
    f = ProfileFact(topic=topic, content=content, pinned=pinned)
    session.add(f)
    session.flush()
    session.commit()
    return f


class TestProfileGreyBand:
    def test_find_grey_band_profile_pairs_lexical_fallback(self, session, monkeypatch):
        # No embedding model available in tests (offline) -> profile's
        # _pair_similarity falls back to SequenceMatcher lexical similarity.
        monkeypatch.setattr(
            "memee.engine.embeddings.embed_document", lambda text: []
        )
        f1 = _mk_fact(
            session, topic="agent_cost_preference",
            content="Prefer a cheaper model for delegated implementation work.",
        )
        f2 = _mk_fact(
            session, topic="subagent_cost_preference",
            content="Prefer cheaper models for delegated coding and audit work.",
        )
        pairs = find_grey_band_profile_pairs(session, low=0.3, high=0.99)
        assert any({p["a"].id, p["b"].id} == {f1.id, f2.id} for p in pairs)

    def test_run_profile_dedup_judge_apply_consolidates(self, session, monkeypatch):
        monkeypatch.setattr(
            "memee.engine.embeddings.embed_document", lambda text: []
        )
        monkeypatch.setattr(
            "memee.engine.llm_extract.health_check", lambda **k: True
        )
        monkeypatch.setattr(
            "memee.engine.llm_extract.chat_completion", lambda *a, **k: _FakeReply.same()
        )
        monkeypatch.setenv("MEMEE_DEDUP_JUDGE_LOW", "0.3")
        f1 = _mk_fact(
            session, topic="local_ai_delegation",
            content="Delegate bounded tasks to local models per the runbook.",
        )
        _mk_fact(
            session, topic="local_model_delegation",
            content="Delegate scoped work to local models using the runbook.",
        )
        stats = run_profile_dedup_judge(session, apply=True)
        assert stats["candidates"] >= 1
        assert stats["merged"] == 1


# ── dream integration: _llm_dedup_pass ──────────────────────────────────────


class TestDreamLlmDedupPass:
    def test_off_by_default(self, session, monkeypatch):
        from memee.engine.dream import _llm_dedup_pass

        monkeypatch.delenv("MEMEE_DREAM_LLM", raising=False)

        def fail_if_called(*a, **k):
            raise AssertionError("must not run when MEMEE_DREAM_LLM is unset")

        monkeypatch.setattr(
            "memee.engine.dedup_judge.run_memory_dedup_judge", fail_if_called
        )
        stats = _llm_dedup_pass(session)
        assert stats == {"merged": 0, "judged": 0, "digest": []}

    def test_enabled_delegates_to_judge_and_reports_digest(self, session, monkeypatch):
        from memee.engine.dream import _llm_dedup_pass

        monkeypatch.setenv("MEMEE_DREAM_LLM", "1")
        monkeypatch.setattr(
            "memee.engine.dedup_judge.run_memory_dedup_judge",
            lambda *a, **k: {
                "merged": 1, "judged": 2, "endpoint_unreachable": False,
                "pairs": [
                    {"winner_id": "w", "winner_title": "Winner", "loser_id": "l",
                     "loser_title": "Loser", "cosine": 0.81},
                ],
            },
        )
        stats = _llm_dedup_pass(session)
        assert stats["merged"] == 1
        assert stats["judged"] == 2
        assert any("Loser" in d and "Winner" in d for d in stats["digest"])

    def test_never_crashes_dream_on_unexpected_failure(self, session, monkeypatch):
        from memee.engine.dream import _llm_dedup_pass

        monkeypatch.setenv("MEMEE_DREAM_LLM", "1")

        def boom(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr("memee.engine.dedup_judge.run_memory_dedup_judge", boom)
        stats = _llm_dedup_pass(session)
        assert stats == {"merged": 0, "judged": 0, "digest": []}


# ── CLI smoke tests ──────────────────────────────────────────────────────────


class TestCliDedupe:
    def _patch_db(self, tmp_path):
        db_path = tmp_path / "test.db"
        from memee import config

        config.settings = config.Settings(db_path=db_path)
        return db_path

    def test_dedupe_without_judge_lists_candidates_only(self, tmp_path, monkeypatch):
        from click.testing import CliRunner

        from memee.cli import cli

        self._patch_db(tmp_path)
        runner = CliRunner()
        runner.invoke(cli, ["init"])
        runner.invoke(
            cli,
            ["record", "lesson", "Godot UI window resize does not verify layout",
             "-t", "godot,ui,qa",
             "-c", "Resizing the window alone does not check content scale."],
        )
        runner.invoke(
            cli,
            ["record", "lesson", "Godot compact screenshot must change logical size",
             "-t", "godot,screenshot,qa",
             "-c", "Must update content_scale_size too, not just window size."],
        )

        from memee.storage.database import get_engine, get_session
        from memee.storage.models import Memory

        session = get_session(get_engine())
        mems = session.query(Memory).all()
        assert len(mems) == 2
        mems[0].embedding = [1.0, 0.0, 0.0]
        mems[1].embedding = [0.8, 0.6, 0.0]
        session.commit()

        result = runner.invoke(cli, ["dedupe"])
        assert result.exit_code == 0
        assert "candidate pair" in result.output
        assert "--judge" in result.output

    def test_profile_dedupe_judge_flag_runs_without_crashing(self, tmp_path, monkeypatch):
        from click.testing import CliRunner

        from memee.cli import cli

        self._patch_db(tmp_path)
        monkeypatch.setattr("memee.engine.embeddings.embed_document", lambda text: [])
        monkeypatch.setattr("memee.engine.llm_extract.health_check", lambda **k: False)

        runner = CliRunner()
        runner.invoke(cli, ["init"])
        runner.invoke(cli, ["profile", "set", "agent_cost_preference",
                             "Prefer a cheaper model for delegated work."])
        runner.invoke(cli, ["profile", "set", "totally_unrelated_topic",
                             "Nike lost sports categories, not inclusivity."])

        result = runner.invoke(cli, ["profile", "dedupe", "--judge"])
        assert result.exit_code == 0
        assert "LLM judge" in result.output
