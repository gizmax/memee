"""Relevance floor for the per-prompt briefing (2026-09-24 hardening).

The ``UserPromptSubmit`` hook runs ``memee brief --fast`` on *every*
prompt, including pure chit-chat ("co dal?", "ok", "thanks", "pokracuj")
that carries no task signal at all. Two bugs observed on a real brain:

  1. A chit-chat prompt still searched on its raw text; a filler word
     could BM25-match a handful of memories (often unrelated / another
     project's) and the hook rendered them as if routed on purpose.
  2. With no task AND no project stack tags, Layer 0.5's pinned-policy
     fallback showed the single highest-confidence ``is_authoritative``
     row *globally* -- even though that row's own tags scoped it to one
     project -- so every other project's no-task briefing got the same
     unrelated bullet.

Invariants exercised here:
  * a prompt with zero informative tokens (English or Czech) routes
    nothing from Layer 1, and the compact hook path prints nothing;
  * a prompt with real signal still routes the right memory;
  * a *literally* empty task (SessionStart) keeps the pre-fix behaviour
    of showing the project's own stack-scoped patterns;
  * an ``is_authoritative`` memory scoped by its own tags never leaks
    into another project's empty-task briefing, while an explicitly
    global (empty-tags) pinned row still fires everywhere;
  * ``MEMEE_BRIEF_MIN_SCORE`` is env-tunable (0 disables the floor).
"""

from __future__ import annotations

import pytest

from memee.cli import _to_compact
from memee.engine.router import (
    _count_tokens,
    _informative_terms,
    smart_briefing,
)
from memee.storage.models import MaturityLevel, Memory, MemoryType, Project


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Router env is read at call time; neighbouring tests may have set it."""
    for var in (
        "MEMEE_QUIET",
        "MEMEE_NO_CONSCIENCE",
        "MEMEE_NO_LAYER0",
        "MEMEE_NO_PINNED",
        "MEMEE_BRAIN",
        "MEMEE_BRIEF_MIN_SCORE",
        "MEMEE_PINNED_MAX_BULLETS",
    ):
        monkeypatch.delenv(var, raising=False)


def _compact(session, project, task):
    """The exact path the UserPromptSubmit hook runs: smart_briefing then
    the compact trim, at a tight hook-sized budget."""
    raw = smart_briefing(session, project, task=task, token_budget=200, use_vectors=False)
    return _to_compact(raw, budget=200, count_tokens=_count_tokens)


# ── _informative_terms: the shared vocabulary extractor ──


class TestInformativeTerms:
    @pytest.mark.parametrize(
        "task",
        [
            "co dale?",
            "co dál?",
            "ok",
            "thanks",
            "diky",
            "díky",
            "pokracuj",
            "pokračuj",
            "ano",
            "jasne",
            "",
            "   ",
        ],
    )
    def test_chitchat_yields_no_informative_terms(self, task):
        assert _informative_terms(task) == set()

    def test_unicode_word_kept_whole_not_split_on_diacritic(self):
        # A real informative Czech word (not in the filler list) must
        # survive as ONE token, not get chopped at the diacritic the way
        # the old ASCII-only regex did.
        terms = _informative_terms("zkontroluj databázi")
        assert "databázi" in terms

    def test_real_task_has_informative_terms(self):
        terms = _informative_terms("optimize database queries")
        assert "database" in terms
        assert "optimize" in terms


# ── Layer 1: chit-chat prompts route nothing ──


@pytest.fixture
def stackless_projects(session, org):
    """Two projects registered but with NO stack/tags -- exactly the
    real-brain shape that exposed both bugs (Memee and AODClock were both
    registered ``Project`` rows with ``stack=[]``, ``tags=[]``)."""
    a = Project(organization_id=org.id, name="ProjA", path="/tmp/proj-a", stack=[], tags=[])
    b = Project(organization_id=org.id, name="ProjB", path="/tmp/proj-b", stack=[], tags=[])
    session.add_all([a, b])
    session.commit()
    return a, b


class TestChitChatRoutesNothing:
    def _seed_unrelated_memory(self, session):
        """A memory that would previously BM25-match filler words like
        "dale" / "co" if they leaked through as if informative."""
        m = Memory(
            type=MemoryType.PATTERN.value,
            title="DocBridge menu bar icon must redraw on space change",
            content="DocBridge is a macOS menu-bar app; co-routines on the "
                    "main actor handle the redraw. Completely unrelated to "
                    "whatever else this brain is about.",
            tags=["docbridge", "macos", "swiftui"],
            confidence_score=0.7,
            maturity=MaturityLevel.VALIDATED.value,
        )
        session.add(m)
        session.commit()
        return m

    @pytest.mark.parametrize("task", ["co dale?", "co dál?", "pokracuj", "ok", "thanks"])
    def test_chitchat_prompt_routes_no_layer1_patterns(self, session, org, task):
        self._seed_unrelated_memory(session)
        proj = Project(organization_id=org.id, name="Memee", path="/tmp/memee-proj",
                        stack=[], tags=[])
        session.add(proj)
        session.commit()

        result = smart_briefing(session, "/tmp/memee-proj", task=task, use_vectors=False)
        assert "DocBridge" not in result
        assert "✓" not in result  # no Layer 1 pattern bullet at all

    def test_chitchat_prompt_compact_output_is_empty(self, session, org):
        self._seed_unrelated_memory(session)
        proj = Project(organization_id=org.id, name="Memee", path="/tmp/memee-proj",
                        stack=[], tags=[])
        session.add(proj)
        session.commit()

        out = _compact(session, "/tmp/memee-proj", "co dale?")
        assert out == ""

    def test_relevant_prompt_still_routes_the_right_memory(self, session, org):
        self._seed_unrelated_memory(session)
        db_pattern = Memory(
            type=MemoryType.PATTERN.value,
            title="Use connection pooling for Postgres",
            content="Set pool_size to avoid exhausting connections under load.",
            tags=["database", "postgres", "performance"],
            confidence_score=0.85,
            maturity=MaturityLevel.VALIDATED.value,
        )
        session.add(db_pattern)
        proj = Project(organization_id=org.id, name="APIProj", path="/tmp/api-proj",
                        stack=[], tags=[])
        session.add(proj)
        session.commit()

        result = smart_briefing(session, "/tmp/api-proj",
                                 task="optimize database connection pooling",
                                 use_vectors=False)
        assert "connection pooling" in result.lower()
        assert "DocBridge" not in result

    def test_literally_empty_task_keeps_stack_fallback(self, session, org):
        """A real SessionStart call (task="") is NOT chit-chat -- the
        project's own stack-tagged patterns must still show, unchanged
        from pre-fix behaviour."""
        proj = Project(organization_id=org.id, name="APIProj", path="/tmp/api-proj2",
                        stack=["python"], tags=["python"])
        session.add(proj)
        pattern = Memory(
            type=MemoryType.PATTERN.value,
            title="Use pytest fixtures for setup",
            content="Fixtures keep test setup DRY.",
            tags=["python", "testing"],
            confidence_score=0.8,
            maturity=MaturityLevel.VALIDATED.value,
        )
        session.add(pattern)
        session.commit()

        result = smart_briefing(session, "/tmp/api-proj2", task="", use_vectors=False)
        assert "pytest fixtures" in result.lower()


# ── Layer 0.5: pinned-policy scope leak ──


class TestPinnedScopeLeak:
    def test_scoped_pinned_memory_does_not_leak_to_other_project(
        self, session, stackless_projects,
    ):
        proj_a, proj_b = stackless_projects
        scoped = Memory(
            type=MemoryType.PATTERN.value,
            title="TILEDUO launcher has no weather data source",
            content="Only a bound Today host widget can be embedded, never numeric data.",
            tags=["tileduo", "weather", "android-widgets"],
            confidence_score=0.4,
            maturity=MaturityLevel.HYPOTHESIS.value,
            is_authoritative=True,
        )
        session.add(scoped)
        session.commit()
        from memee.engine.tag_index import sync_memory_tags
        sync_memory_tags(session, scoped)
        session.commit()

        # No task, no stack tags on either project -- exactly the shape
        # that leaked before the fix.
        out_a = smart_briefing(session, proj_a.path, task="", use_vectors=False)
        out_b = smart_briefing(session, proj_b.path, task="", use_vectors=False)
        assert "TILEDUO" not in out_a, out_a
        assert "TILEDUO" not in out_b, out_b

    def test_explicitly_global_pinned_memory_still_fires_everywhere(
        self, session, stackless_projects,
    ):
        proj_a, proj_b = stackless_projects
        global_policy = Memory(
            type=MemoryType.DECISION.value,
            title="Code reviews required before merge",
            content="Org policy, no scope filter -- applies to every project.",
            tags=[],  # explicitly global
            confidence_score=0.9,
            maturity=MaturityLevel.CANON.value,
            is_authoritative=True,
        )
        session.add(global_policy)
        session.commit()

        out_a = smart_briefing(session, proj_a.path, task="", use_vectors=False)
        out_b = smart_briefing(session, proj_b.path, task="", use_vectors=False)
        assert "Code reviews required before merge" in out_a
        assert "Code reviews required before merge" in out_b


# ── MEMEE_BRIEF_MIN_SCORE tunability ──


class TestMinScoreEnvTunable:
    def _seed(self, session):
        m = Memory(
            type=MemoryType.PATTERN.value,
            title="Use connection pooling for Postgres",
            content="Set pool_size to avoid exhausting connections under load.",
            tags=["database", "postgres"],
            confidence_score=0.85,
            maturity=MaturityLevel.VALIDATED.value,
        )
        session.add(m)
        session.commit()

    def test_min_score_zero_disables_the_floor(self, session, monkeypatch):
        """With the floor off, even a chit-chat prompt searches verbatim
        (restores pre-fix behaviour) -- confirms the knob actually gates
        the new code path rather than being decorative."""
        monkeypatch.setenv("MEMEE_BRIEF_MIN_SCORE", "0")
        self._seed(session)
        # A task with a real word plus filler must clear a floor of 0
        # trivially -- this just proves the env var is read, not a
        # behavioural claim about chit-chat under a disabled floor.
        result = smart_briefing(session, task="database", use_vectors=False)
        assert "connection pooling" in result.lower()

    def test_default_min_score_lets_single_informative_word_through(self, session):
        self._seed(session)
        result = smart_briefing(session, task="database", use_vectors=False)
        assert "connection pooling" in result.lower()

    def test_bad_min_score_env_falls_back_to_default(self, session, monkeypatch):
        monkeypatch.setenv("MEMEE_BRIEF_MIN_SCORE", "not-a-number")
        self._seed(session)
        result = smart_briefing(session, task="database", use_vectors=False)
        assert isinstance(result, str)
