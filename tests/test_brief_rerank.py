"""Cross-encoder gate for the per-prompt briefing: off by default, replaces
the cosine floor when a model is configured, falls back when it cannot load.
No real model: ``brief_rerank._load`` is monkeypatched."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from memee.engine import brief_rerank


class _Fake:
    def __init__(self, scores):
        self.scores, self.calls = scores, []

    def predict(self, pairs, **kw):
        self.calls.append(pairs[0])
        doc = pairs[0][1]
        return [next(v for k, v in self.scores.items() if k in doc)]


def _m(i, title):
    return SimpleNamespace(id=i, title=title, content="body " * 300)


def test_off_without_a_model(monkeypatch):
    monkeypatch.delenv("MEMEE_BRIEF_RERANK_MODEL", raising=False)
    monkeypatch.setattr(brief_rerank, "_load", lambda n: pytest.fail("must not load"))
    assert brief_rerank.make_scorer("retry queue backoff") is None


def test_scores_are_cached_and_text_is_capped(monkeypatch):
    fake = _Fake({"alpha": 0.4, "beta": 0.0001})
    monkeypatch.setenv("MEMEE_BRIEF_RERANK_MODEL", "some/model")
    monkeypatch.setenv("MEMEE_BRIEF_RERANK_CHARS", "50")
    monkeypatch.setattr(brief_rerank, "_load", lambda n: fake)
    scorer = brief_rerank.make_scorer("retry queue backoff")
    a, b = _m("a", "alpha rule"), _m("b", "beta rule")
    assert scorer(a) == pytest.approx(0.4) and scorer(b) == pytest.approx(0.0001)
    assert scorer(a) == pytest.approx(0.4)
    assert len(fake.calls) == 2
    assert all(len(doc) <= len("alpha rule\n") + 50 for _q, doc in fake.calls)
    assert brief_rerank.make_scorer("   ") is None


def test_unloadable_model_means_no_scorer(monkeypatch):
    monkeypatch.setenv("MEMEE_BRIEF_RERANK_MODEL", "broken/model")
    monkeypatch.setattr(brief_rerank, "_load", lambda n: None)
    assert brief_rerank.make_scorer("retry queue backoff") is None


def test_min_score_env(monkeypatch):
    monkeypatch.delenv("MEMEE_BRIEF_RERANK_MIN", raising=False)
    assert brief_rerank.min_score() == brief_rerank.DEFAULT_MIN
    monkeypatch.setenv("MEMEE_BRIEF_RERANK_MIN", "0.3")
    assert brief_rerank.min_score() == 0.3
    monkeypatch.setenv("MEMEE_BRIEF_RERANK_MIN", "junk")
    assert brief_rerank.min_score() == brief_rerank.DEFAULT_MIN
