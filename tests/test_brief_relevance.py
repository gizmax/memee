"""Per-prompt relevance gate (2026-11 audit: ~1% of hook bullets were used).

Rules, all applied only to the per-prompt path (``per_prompt=True``):
  * a prompt needs >= MEMEE_BRIEF_PROMPT_MIN_TERMS (2) informative terms;
  * a memory scoped to another project needs >= MEMEE_BRIEF_FOREIGN_MIN_TERMS
    (2) distinct term hits in title/tags;
  * a term glued into an identifier (``stav-opravy-C``) is not a body match;
  * a ``<pasted_content>`` block is cut to a capped prefix for routing.
"""

from __future__ import annotations

import pytest

from memee.engine.brief_trim import prompt_for_routing
from memee.engine.router import (
    _identifier_free_hit,
    _informative_terms,
    smart_briefing,
)
from memee.storage.models import MaturityLevel, Memory, MemoryType, Project


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in (
        "MEMEE_QUIET", "MEMEE_NO_CONSCIENCE", "MEMEE_NO_LAYER0", "MEMEE_NO_PINNED",
        "MEMEE_BRAIN", "MEMEE_BRIEF_MIN_SCORE", "MEMEE_BRIEF_PROMPT_MIN_TERMS",
        "MEMEE_BRIEF_FOREIGN_MIN_TERMS", "MEMEE_BRIEF_PROMPT_GATE",
        "MEMEE_BRIEF_PASTE_CHARS",
    ):
        monkeypatch.delenv(var, raising=False)


def _mem(session, title, content, tags, project=None, maturity=MaturityLevel.VALIDATED.value):
    m = Memory(
        type=MemoryType.PATTERN.value, title=title, content=content, tags=tags,
        confidence_score=0.8, maturity=maturity,
    )
    session.add(m)
    session.commit()
    if project is not None:
        from memee.storage.models import ProjectMemory
        session.add(ProjectMemory(project_id=project.id, memory_id=m.id))
        session.commit()
    return m


@pytest.fixture
def home(session, org):
    p = Project(organization_id=org.id, name="Memee", path="/tmp/home-proj", stack=[], tags=[])
    other = Project(organization_id=org.id, name="Orbita", path="/tmp/orbita", stack=[], tags=[])
    session.add_all([p, other])
    session.commit()
    return p, other


def _brief(session, task, per_prompt=True):
    return smart_briefing(session, "/tmp/home-proj", task=task, token_budget=400,
                          use_vectors=False, per_prompt=per_prompt)


class TestPromptFloor:
    @pytest.mark.parametrize("task", ["stav?", "status?", "update", "novinky", "and?"])
    def test_single_token_status_prompts_route_nothing(self, session, home, task):
        _mem(session, "Stav opravy for the router and status page", "stav status update novinky",
             ["router"])
        assert "✓" not in _brief(session, task)

    def test_status_words_are_fillers(self):
        for w in ("stav", "status", "update", "novinky"):
            assert _informative_terms(w) == set()

    def test_one_term_prompt_blocked_two_terms_routes(self, session, home):
        _mem(session, "Use connection pooling for Postgres", "Set pool_size.",
             ["database", "postgres"])
        assert "✓" not in _brief(session, "postgres?")
        assert "pooling" in _brief(session, "postgres connection pooling").lower()

    def test_explicit_task_path_keeps_old_floor(self, session, home):
        _mem(session, "Use connection pooling for Postgres", "Set pool_size.",
             ["database", "postgres"])
        assert "pooling" in _brief(session, "postgres", per_prompt=False).lower()

    def test_env_lowers_floor(self, session, home, monkeypatch):
        monkeypatch.setenv("MEMEE_BRIEF_PROMPT_MIN_TERMS", "1")
        _mem(session, "Use connection pooling for Postgres", "Set pool_size.",
             ["database", "postgres"])
        assert "pooling" in _brief(session, "postgres").lower()

    def test_gate_kill_switch(self, session, home, monkeypatch):
        monkeypatch.setenv("MEMEE_BRIEF_PROMPT_GATE", "0")
        _mem(session, "Use connection pooling for Postgres", "Set pool_size.",
             ["database", "postgres"])
        assert "pooling" in _brief(session, "postgres").lower()


class TestForeignProject:
    def test_foreign_linked_memory_needs_two_title_hits(self, session, home):
        _, other = home
        _mem(session, "Orbita review checklist for submission", "Steps for the review.",
             ["orbita", "appstore"], project=other, maturity=MaturityLevel.VALIDATED.value)
        # one title/tag hit ("review") -> blocked
        assert "Orbita" not in _brief(session, "review the router changes")
        # two distinct hits -> allowed
        assert "Orbita" in _brief(session, "review orbita submission checklist")

    def test_foreign_by_tag_name_without_link(self, session, home):
        # Unlinked memory tagged with another registered project's name.
        _mem(session, "Apple review rejected IAP products", "Paid apps agreement missing.",
             ["Orbita", "iap"])
        assert "IAP" not in _brief(session, "review the router changes")
        assert "IAP" in _brief(session, "apple review rejected")

    def test_foreign_by_project_name_in_title(self, session, home):
        # No link, generic tags: the project only shows in the title.
        _mem(session, "Orbita shows the phone address from the health URL",
             "Copy the probed host into the header.", ["decision"])
        assert "phone address" not in _brief(session, "briefing shows memories from another project")
        assert "phone address" in _brief(session, "phone address health url header")

    def test_global_memory_unaffected(self, session, home):
        _mem(session, "Use connection pooling for Postgres", "Set pool_size.",
             ["database", "postgres"])
        assert "pooling" in _brief(session, "postgres connection pooling").lower()

    def test_foreign_env_lowers_bar(self, session, home, monkeypatch):
        monkeypatch.setenv("MEMEE_BRIEF_FOREIGN_MIN_TERMS", "1")
        _, other = home
        _mem(session, "Orbita review checklist for submission", "Steps.",
             ["orbita"], project=other)
        assert "Orbita" in _brief(session, "review the router changes")


class TestIdentifierMatches:
    @pytest.mark.parametrize("text,hit", [
        ("pushed to the hartmann/stav-opravy-a branch", False),
        ("see stav_opravy.json", False),
        ("the stav of things", True),
        ("stav: ok", True),
        ("x-stav", False),
    ])
    def test_identifier_free_hit(self, text, hit):
        assert _identifier_free_hit("stav", text) is hit

    def test_branch_name_body_match_does_not_route(self, session, home):
        _mem(session, "Feature committed but not pushed",
             "Committed to the hartmann/stav-opravy-A branch, never pushed upstream.",
             ["git", "workflow"])
        assert "committed but not pushed" not in _brief(session, "jak je na tom stav opravy").lower()
        assert "committed but not pushed" not in _brief(session, "stav opravy").lower()

    def test_own_memory_with_title_hit_routes(self, session, home):
        _mem(session, "Opravy workflow: stav of repairs tracked in git", "Details.", ["git"])
        assert "workflow" in _brief(session, "git opravy workflow").lower()


class TestPastedContent:
    def test_own_words_plus_capped_prefix(self):
        paste = "X" * 300 + " tail-secret-" + "Y" * 500
        out = prompt_for_routing(f"ted mi claude pise\n<pasted_content id=\"1\">\n{paste}\n</pasted_content>")
        assert out.startswith("ted mi claude pise")
        assert "tail-secret" not in out
        assert len(out) < 300

    def test_no_paste_unchanged(self):
        assert prompt_for_routing("plain prompt") == "plain prompt"

    def test_env_cap_zero_drops_paste(self, monkeypatch):
        monkeypatch.setenv("MEMEE_BRIEF_PASTE_CHARS", "0")
        out = prompt_for_routing("hello there <pasted_content id=\"1\">secret text</pasted_content>")
        assert "secret" not in out and out.startswith("hello there")

    def test_unclosed_block_is_handled(self):
        out = prompt_for_routing("my words <pasted_content id=\"2\">" + "z" * 1000)
        assert out.startswith("my words") and len(out) < 300


# ── 2026-11-14 audit: three holes in the gate ──


class TestExpansionDoesNotCountAsEvidence:
    """``_expand_query`` turned "test" into four terms and cleared the
    two-term floor; "napiš" counted as the second term of "napiš test"."""

    def _seed(self, session):
        _mem(session, "Passing acceptance tests can mask spec-violating bugs",
             "calc.py add() only tested with positive operands.", ["testing", "python"])
        _mem(session, "Seeding RNG in test setup does not guarantee determinism",
             "The code under test ignored the seed.", ["testing", "unit"])

    @pytest.mark.parametrize("task", ["test", "napiš test", "write tests", "test?"])
    def test_one_topic_word_routes_nothing(self, session, home, task):
        self._seed(session)
        out = _brief(session, task)
        assert "acceptance" not in out.lower()
        assert "rng" not in out.lower()

    def test_two_real_terms_still_route(self, session, home):
        self._seed(session)
        assert "rng" in _brief(session, "seeding rng determinism").lower()

    def test_explicit_path_keeps_expansion(self, session, home):
        self._seed(session)
        # ``memee brief --task`` / get_briefing: the old floor of one
        # (expanded) term is unchanged.
        out = _brief(session, "test", per_prompt=False).lower()
        assert "acceptance" in out or "rng" in out

    def test_imperatives_are_fillers(self):
        for w in ("napiš", "napis", "udělej", "zkus", "write", "show"):
            assert _informative_terms(w) == set()


class TestPromptLengthCap:
    def test_long_prompt_is_capped_before_search(self, session, home, monkeypatch):
        import memee.engine.search as search_mod

        seen: list[str] = []
        real = search_mod.search_memories

        def spy(sess, query, *a, **kw):
            seen.append(query)
            return real(sess, query, *a, **kw)

        monkeypatch.setattr(search_mod, "search_memories", spy)
        prompt = "router gate review " + ("lorem ipsum dolor sit amet " * 800)
        _brief(session, prompt)
        assert seen, "a two-term prompt must still search"
        assert all(len(q) <= 600 for q in seen)

    def test_env_sets_the_cap(self, session, home, monkeypatch):
        from memee.engine.brief_terms import cap_prompt

        monkeypatch.setenv("MEMEE_BRIEF_PROMPT_CHARS", "20")
        assert len(cap_prompt("alpha beta gamma delta epsilon zeta eta")) <= 20
        monkeypatch.setenv("MEMEE_BRIEF_PROMPT_CHARS", "0")
        assert cap_prompt("x" * 5000) == "x" * 5000

    def test_term_cap(self, monkeypatch):
        from memee.engine.brief_terms import prompt_terms

        text = " ".join(f"word{chr(97 + i)}{chr(97 + j)}" for i in range(10) for j in range(10))
        text = " ".join(w.replace("0", "") for w in text.split())
        assert len(prompt_terms(text)) == 16
        monkeypatch.setenv("MEMEE_BRIEF_PROMPT_MAX_TERMS", "3")
        assert len(prompt_terms(text)) == 3

    def test_20kb_prompt_does_not_leak_foreign_memory(self, session, home):
        _, other = home
        # Two title hits ("submission", "checklist") exist only deep in the
        # prompt, past the cap. Uncapped, hundreds of terms cleared the bar.
        _mem(session, "Orbita review checklist for submission", "Steps for the review.",
             ["orbita", "appstore"], project=other)
        prompt = ("please review the router gate code path " * 20) + (
            "submission checklist appstore " * 700)
        assert len(prompt) > 19_000
        assert "Orbita" not in _brief(session, prompt)


class TestForeignDetection:
    def test_multiword_project_name_in_title_is_foreign(self, session, org):
        home_p = Project(organization_id=org.id, name="Memee", path="/tmp/home-proj",
                         stack=[], tags=[])
        contoso = Project(organization_id=org.id, name="Contoso Brand",
                         path="/tmp/contoso-brand", stack=[], tags=[])
        session.add_all([home_p, contoso])
        session.commit()
        _mem(session, "Contoso Brand tone of voice splits media types",
             "Media types are split by tone of voice.", ["marketing"])
        # One title hit ("voice") would do for an own memory; a foreign one
        # needs two.
        assert "tone of voice" not in _brief(session, "voice assistant latency budget")
        assert "tone of voice" in _brief(session, "tone voice media types")

    def test_task_term_equal_to_tag_does_not_cancel_foreign(self, session, home):
        # ``brand`` is in the prompt and on the memory; that used to put the
        # memory in the home vocabulary and switch the foreign bar off.
        _mem(session, "Apple review rejected IAP products", "Paid apps agreement missing.",
             ["Orbita", "brand"])
        assert "IAP" not in _brief(session, "brand router changes")

    def test_stack_tag_still_makes_it_home(self, session, org):
        p = Project(organization_id=org.id, name="Memee", path="/tmp/home-proj",
                    stack=["orbita"], tags=[])
        other = Project(organization_id=org.id, name="Orbita", path="/tmp/orbita",
                        stack=[], tags=[])
        session.add_all([p, other])
        session.commit()
        _mem(session, "Apple review rejected IAP products", "Paid apps agreement missing.",
             ["Orbita", "iap"])
        # Home's own stack names the tag: not foreign, one title hit + one
        # more term is enough.
        assert "IAP" in _brief(session, "review rejected router")


class TestIdentifierSuffix:
    @pytest.mark.parametrize("term,text,hit", [
        ("api", "the apiary is busy", False),
        ("api", "call the api now", True),
        ("test", "two tests failed", True),
        ("test", "testing the parser", True),
        ("test", "testamentary trust", False),
        ("stav", "podle stavu opravy", True),
    ])
    def test_suffix_rule(self, term, text, hit):
        assert _identifier_free_hit(term, text) is hit


class TestFunctionWords:
    @pytest.mark.parametrize("word", ["pro", "při", "per", "bez", "und", "para"])
    def test_function_words_are_not_topic_terms(self, word):
        assert _informative_terms(f"{word} routeru") == {"routeru"}

    def test_preposition_does_not_route_foreign_language_memory(self, session, home):
        _mem(session, "Whisper přepis dělá smyčky", "Pro cizí jazyky per okno.",
             ["whisper"])
        assert "smyčky" not in _brief(session, "oprav per-prompt gate v routeru pro cizí projekty")
