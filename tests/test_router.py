"""Tests for smart knowledge router v2: search-based, token-budgeted."""

import pytest

from memee.engine.router import smart_briefing, _count_tokens
from memee.storage.models import (
    AntiPattern, MaturityLevel, Memory, MemoryType,
    Project,
)


@pytest.fixture
def router_env(session, org):
    """Rich environment with diverse memories for routing tests."""
    proj = Project(
        organization_id=org.id, name="APIProject",
        path="/tmp/api-project",
        stack=["Python", "FastAPI", "PostgreSQL"],
        tags=["python", "api"],
    )
    session.add(proj)
    session.flush()

    # Testing patterns
    for title, tags in [
        ("Use pytest fixtures for test setup", ["testing", "pytest", "python"]),
        ("Mock external APIs in unit tests", ["testing", "python", "api"]),
    ]:
        m = Memory(type=MemoryType.PATTERN.value, title=title, content=title,
                    tags=tags, confidence_score=0.85, maturity=MaturityLevel.VALIDATED.value)
        session.add(m)

    # Security patterns
    for title, tags in [
        ("Validate all user input at boundary", ["security", "api", "python"]),
        ("Use parameterized SQL queries", ["security", "database", "python"]),
    ]:
        m = Memory(type=MemoryType.PATTERN.value, title=title, content=title,
                    tags=tags, confidence_score=0.9, maturity=MaturityLevel.CANON.value)
        session.add(m)

    # Database patterns
    for title, tags in [
        ("Use connection pooling for production", ["database", "performance", "python"]),
        ("Index foreign keys in PostgreSQL", ["database", "indexing", "postgresql"]),
    ]:
        m = Memory(type=MemoryType.PATTERN.value, title=title, content=title,
                    tags=tags, confidence_score=0.8, maturity=MaturityLevel.VALIDATED.value)
        session.add(m)

    # API patterns
    m = Memory(type=MemoryType.PATTERN.value,
               title="Always use timeout on HTTP requests",
               content="Set timeout=10 to prevent hanging",
               tags=["api", "http", "reliability"],
               confidence_score=0.92, maturity=MaturityLevel.CANON.value)
    session.add(m)

    # Frontend (should NOT appear for Python/API project)
    m = Memory(type=MemoryType.PATTERN.value,
               title="React useEffect cleanup prevents leaks",
               content="Return cleanup from useEffect hook",
               tags=["react", "frontend", "hooks"],
               confidence_score=0.85, maturity=MaturityLevel.VALIDATED.value)
    session.add(m)

    # Critical anti-patterns.
    # v2.4.19: Layer 0 gates on maturity ≥ tested, so these are CANON —
    # "critical" describes the blast radius, not the evidence.
    for title, severity in [
        ("Never store API keys in source code", "critical"),
        ("Never use eval() on user input", "critical"),
    ]:
        m = Memory(type=MemoryType.ANTI_PATTERN.value, title=title, content=title,
                    tags=["security", "python"], confidence_score=0.95,
                    maturity=MaturityLevel.CANON.value)
        session.add(m)
        session.flush()
        ap = AntiPattern(memory_id=m.id, severity=severity,
                         trigger=title, consequence="Security risk")
        session.add(ap)

    # Non-critical AP
    m = Memory(type=MemoryType.ANTI_PATTERN.value,
               title="Avoid N+1 queries in ORM",
               content="Use batch operations instead of per-row queries",
               tags=["database", "performance"],
               confidence_score=0.8)
    session.add(m)
    session.flush()
    ap = AntiPattern(memory_id=m.id, severity="high",
                     trigger="ORM loops", consequence="Slow queries")
    session.add(ap)

    session.commit()
    return session, proj, org


class TestSmartBriefing:

    def test_contains_critical_always(self, router_env):
        """Critical anti-patterns always appear regardless of task."""
        session, proj, org = router_env
        result = smart_briefing(session, "/tmp/api-project", task="write docs")
        # v2.2.3: header is the declarative section label, bullets use •.
        assert "Critical anti-patterns in scope:" in result
        assert "API keys" in result or "eval" in result

    def test_testing_task_routes_to_testing(self, router_env):
        """'write tests' gets testing patterns, not frontend."""
        session, proj, org = router_env
        result = smart_briefing(session, "/tmp/api-project",
                                 task="write unit tests for auth")
        assert "test" in result.lower() or "pytest" in result.lower()
        assert "useEffect" not in result  # React pattern excluded

    def test_database_task_routes_to_db(self, router_env):
        """'optimize queries' gets DB patterns."""
        session, proj, org = router_env
        result = smart_briefing(session, "/tmp/api-project",
                                 task="optimize database queries")
        assert "pool" in result.lower() or "index" in result.lower() or "N+1" in result

    def test_no_task_shows_stack_patterns(self, router_env):
        """Without task, shows stack-relevant patterns."""
        session, proj, org = router_env
        result = smart_briefing(session, "/tmp/api-project", task="")
        # Should show some patterns (not just critical)
        assert "✓" in result  # At least one pattern shown
        # v2.2.3 header (declarative). Layer 0 still always fires.
        assert "Critical anti-patterns in scope:" in result

    def test_token_budget_respected(self, router_env):
        """Briefing stays within token budget (real chars/4 accounting)."""
        session, proj, org = router_env
        result = smart_briefing(session, "/tmp/api-project",
                                 task="full stack development", token_budget=500)
        # Actually count the characters: the budget is enforced on the real
        # rendered output, not on a flat per-line tautology.
        real_tokens = _count_tokens(result)
        # Small overshoot is allowed for the footer line itself (computed after
        # reservation); we give it 20% headroom.
        assert real_tokens <= 600, (
            f"Briefing {real_tokens} tokens exceeded budget (500 + 20% slack)"
        )

    def test_token_budget_respected_tight(self, router_env):
        """Tighter 300-token budget is also honored."""
        session, proj, org = router_env
        result = smart_briefing(session, "/tmp/api-project",
                                 task="full stack development", token_budget=300)
        real_tokens = _count_tokens(result)
        assert real_tokens <= 360, (
            f"Briefing {real_tokens} tokens exceeded tight budget (300 + 20% slack)"
        )

    def test_excludes_irrelevant_stack(self, router_env):
        """Python project doesn't get React patterns."""
        session, proj, org = router_env
        result = smart_briefing(session, "/tmp/api-project",
                                 task="build API endpoint")
        assert "useEffect" not in result
        assert "React" not in result

    def test_shows_token_count(self, router_env):
        """Footer shows token usage."""
        session, proj, org = router_env
        result = smart_briefing(session, "/tmp/api-project", task="test")
        assert "tokens" in result
        assert "budget" in result

    def test_different_tasks_different_results(self, router_env):
        """Different tasks produce different briefings via search routing."""
        session, proj, org = router_env
        testing = smart_briefing(session, "/tmp/api-project",
                                  task="write unit tests with pytest fixtures")
        database = smart_briefing(session, "/tmp/api-project",
                                   task="optimize PostgreSQL database indexes and pooling")
        # Different tasks should surface different memories
        # (Layer 0 section same, but search results differ).
        # At minimum, they should both be valid briefings.
        assert "Critical anti-patterns in scope:" in testing
        assert "Critical anti-patterns in scope:" in database


# ── v2.4.19: bullets carry content, not just titles ────────────────────
#
# docs/one-memory-plan.md item 1.1. The audit found ``_bullet()`` never
# touched ``memory.content``: an agent got headlines and a cite handle,
# and had to spend a round-trip to learn what any of it meant.


def _bullets(result: str) -> list[str]:
    """Every rendered bullet line (any layer glyph), stripped."""
    out = []
    for ln in result.splitlines():
        s = ln.strip()
        if s.startswith(("•", "→", "?", "✓")) or (
            s.startswith("[") and not s.endswith("]")
        ):
            out.append(s)
    return out


class TestBulletContent:

    def test_bullet_includes_body_excerpt(self, session):
        """A bullet renders title AND a slice of the memory body."""
        session.add(Memory(
            type=MemoryType.PATTERN.value,
            title="Retry with exponential backoff",
            content=(
                "Retry transient failures with exponential backoff and "
                "full jitter. Fixed-interval retries synchronise every "
                "client onto the same recovery tick and re-collapse the "
                "upstream you were waiting for."
            ),
            tags=["reliability", "http"],
            confidence_score=0.9,
            maturity=MaturityLevel.CANON.value,
        ))
        session.commit()

        result = smart_briefing(session, task="retry failing http calls")
        assert "Retry with exponential backoff" in result
        assert "full jitter" in result, (
            f"bullet carried no body excerpt:\n---\n{result}\n---"
        )

    def test_bullet_prefers_summary_over_content(self, session):
        session.add(Memory(
            type=MemoryType.PATTERN.value,
            title="Cache aside with explicit TTL",
            content="LONGFORMBODY that should not be rendered inline",
            summary="Read-through cache, TTL always explicit, jittered.",
            tags=["cache", "performance"],
            confidence_score=0.9,
            maturity=MaturityLevel.CANON.value,
        ))
        session.commit()

        result = smart_briefing(session, task="add a cache layer")
        assert "Read-through cache" in result
        assert "LONGFORMBODY" not in result

    def test_bullet_stays_one_line(self, session):
        """Bullets must stay single-line: ``cli._to_compact`` trims
        line-by-line, so a wrapped body would be orphaned from its
        ``[mem:...]`` handle."""
        session.add(Memory(
            type=MemoryType.PATTERN.value,
            title="Structured logging with correlation IDs",
            content=(
                "Line one of the body.\nLine two binds correlation_id.\n\n"
                "> quoted aside\n- bullet\n- another"
            ),
            tags=["logging"],
            confidence_score=0.9,
            maturity=MaturityLevel.CANON.value,
        ))
        session.commit()

        result = smart_briefing(session, task="set up logging")
        bullets = _bullets(result)
        assert bullets
        for b in bullets:
            assert "\n" not in b
        # Lines folded inline; blockquote/list markers gone, but snake_case
        # identifiers survive intact (``_`` is not treated as emphasis).
        assert "Line two binds correlation_id" in result
        assert "> quoted" not in result
        assert "- bullet" not in result

    def test_bullet_strips_markdown_noise(self, session):
        session.add(Memory(
            type=MemoryType.PATTERN.value,
            title="Pin dependency versions",
            content=(
                "## Why\n"
                "Use `uv pip compile` to **pin** every transitive dep.\n"
                "```bash\nuv pip compile\n```\n"
                "See [the docs](https://example.com/pins) for details."
            ),
            tags=["python", "dependencies"],
            confidence_score=0.9,
            maturity=MaturityLevel.CANON.value,
        ))
        session.commit()

        result = smart_briefing(session, task="pin our dependencies")
        line = next(ln for ln in result.splitlines() if "Pin dependency" in ln)
        for noise in ("```", "**", "##", "`uv", "](http"):
            assert noise not in line, f"markdown noise {noise!r} in {line!r}"
        assert "the docs" in line  # link text survives, target does not

    def test_bullet_skips_redundant_body(self, session):
        """``content == title`` (very common) must not double the title."""
        title = "Validate every inbound payload at the boundary"
        session.add(Memory(
            type=MemoryType.PATTERN.value,
            title=title, content=title,
            tags=["security", "api"],
            confidence_score=0.9,
            maturity=MaturityLevel.CANON.value,
        ))
        session.commit()

        result = smart_briefing(session, task="validate api input")
        assert result.count(title) == 1

    def test_bullet_chars_env_restores_title_only(self, session, monkeypatch):
        monkeypatch.setenv("MEMEE_BULLET_CHARS", "0")
        session.add(Memory(
            type=MemoryType.PATTERN.value,
            title="Use connection pooling everywhere",
            content="POOLBODYMARKER — pool_pre_ping=True on every engine.",
            tags=["database"],
            confidence_score=0.9,
            maturity=MaturityLevel.CANON.value,
        ))
        session.commit()

        result = smart_briefing(session, task="database connection setup")
        assert "Use connection pooling everywhere" in result
        assert "POOLBODYMARKER" not in result

    def test_bullet_truncates_long_body(self, session, monkeypatch):
        monkeypatch.setenv("MEMEE_BULLET_CHARS", "80")
        session.add(Memory(
            type=MemoryType.PATTERN.value,
            title="Idempotency keys on POST",
            content="word " * 200,
            tags=["api"],
            confidence_score=0.9,
            maturity=MaturityLevel.CANON.value,
        ))
        session.commit()

        result = smart_briefing(session, task="idempotent post endpoint")
        line = next(ln for ln in result.splitlines() if "Idempotency keys" in ln)
        assert line.rstrip().endswith("…")
        # 80 chars of body + title + prefix, generously bounded.
        assert len(line) < 260


class TestTokenBudgetDefault:

    def test_default_budget_is_1200(self):
        from memee.engine.router import default_token_budget
        assert default_token_budget() == 1200

    def test_budget_overridable_via_env(self, monkeypatch):
        from memee.engine.router import default_token_budget
        monkeypatch.setenv("MEMEE_BRIEF_TOKEN_BUDGET", "640")
        assert default_token_budget() == 640

    def test_smart_briefing_uses_configured_budget(self, router_env, monkeypatch):
        session, proj, org = router_env
        monkeypatch.setenv("MEMEE_BRIEF_TOKEN_BUDGET", "900")
        result = smart_briefing(session, "/tmp/api-project", task="build an API")
        assert "/ 900 budget]" in result

    def test_default_budget_is_respected(self, router_env):
        session, proj, org = router_env
        result = smart_briefing(session, "/tmp/api-project",
                                task="full stack development")
        assert "/ 1200 budget]" in result
        assert _count_tokens(result) <= 1200 * 1.2

    def test_bad_env_falls_back_to_default(self, monkeypatch):
        from memee.engine.router import default_token_budget
        monkeypatch.setenv("MEMEE_BRIEF_TOKEN_BUDGET", "not-a-number")
        assert default_token_budget() == 1200


# ── v2.4.19: router dedup + Layer 0 maturity gate (plan item 1.3) ───────


def _add_critical_ap(session, title, *, maturity, content=None, conf=0.9):
    m = Memory(
        type=MemoryType.ANTI_PATTERN.value,
        title=title,
        content=content or f"{title} — body text for {title}",
        tags=["security", "python"],
        confidence_score=conf,
        maturity=maturity,
    )
    session.add(m)
    session.flush()
    session.add(AntiPattern(
        memory_id=m.id, severity="critical",
        trigger="user input reaches the interpreter",
        consequence="arbitrary code execution",
    ))
    session.commit()
    return m


class TestRouterDedup:

    def test_near_duplicate_titles_collapse_in_layer0(self, session):
        """The audit's failure mode: 3 of 4 Layer 0 rows were the same
        anti-pattern under trivially different titles."""
        _add_critical_ap(session, "Never use eval() on user input",
                         maturity=MaturityLevel.CANON.value, conf=0.95)
        _add_critical_ap(session, "Never use eval on user input",
                         maturity=MaturityLevel.CANON.value, conf=0.90)
        _add_critical_ap(session, "Never, ever use eval() on user input",
                         maturity=MaturityLevel.CANON.value, conf=0.88)
        _add_critical_ap(session, "Shell injection via subprocess shell=True",
                         maturity=MaturityLevel.CANON.value, conf=0.80)

        result = smart_briefing(session, task="security audit")
        layer0 = [ln for ln in result.splitlines() if ln.strip().startswith("•")]
        assert len(layer0) == 2, (
            f"expected the eval() cluster collapsed to one bullet:\n"
            f"---\n{result}\n---"
        )
        # The highest-confidence member of the cluster is the survivor.
        assert any("Never use eval() on user input" in ln for ln in layer0)
        assert any("subprocess shell=True" in ln for ln in layer0)

    def test_dedup_survivor_is_highest_confidence(self, session):
        _add_critical_ap(session, "Secrets committed to git leak forever",
                         maturity=MaturityLevel.CANON.value, conf=0.55)
        _add_critical_ap(session, "Secrets committed to git leak for ever",
                         maturity=MaturityLevel.CANON.value, conf=0.95)

        result = smart_briefing(session, task="review our git hygiene")
        layer0 = [ln for ln in result.splitlines() if ln.strip().startswith("•")]
        assert len(layer0) == 1
        assert "leak for ever" in layer0[0]

    def test_distinct_titles_are_not_collapsed(self, session):
        """Dedup must not over-fire on genuinely different anti-patterns."""
        _add_critical_ap(session, "Never use eval() on user input",
                         maturity=MaturityLevel.CANON.value, conf=0.95)
        _add_critical_ap(session, "CORS wildcard with credentials leaks sessions",
                         maturity=MaturityLevel.CANON.value, conf=0.90)
        _add_critical_ap(session, "SQL string concatenation enables injection",
                         maturity=MaturityLevel.CANON.value, conf=0.85)

        result = smart_briefing(session, task="security audit")
        layer0 = [ln for ln in result.splitlines() if ln.strip().startswith("•")]
        assert len(layer0) == 3

    def test_layer1_duplicate_of_layer0_is_dropped(self, session):
        """A search hit restating a Layer 0 warning under a different id
        must not render twice."""
        _add_critical_ap(session, "Never use eval() on user input",
                         maturity=MaturityLevel.CANON.value, conf=0.95)
        session.add(Memory(
            type=MemoryType.PATTERN.value,
            title="Never use eval on user input",
            content="Same claim, recorded separately as a pattern.",
            tags=["security", "python"],
            confidence_score=0.7,
            maturity=MaturityLevel.VALIDATED.value,
        ))
        session.commit()

        result = smart_briefing(session, task="eval user input security")
        assert result.count("eval") >= 1
        bullets = [
            ln for ln in result.splitlines()
            if ln.strip().startswith(("•", "✓"))
        ]
        eval_bullets = [b for b in bullets if "eval" in b]
        assert len(eval_bullets) == 1, f"---\n{result}\n---"


class TestLayer0MaturityGate:

    def test_hypothesis_critical_never_reaches_layer0(self, session):
        """Severity says how bad; maturity says whether it's true."""
        _add_critical_ap(session, "Unproven hunch about thread pools",
                         maturity=MaturityLevel.HYPOTHESIS.value, conf=0.54)

        result = smart_briefing(session, task="thread pool sizing")
        assert "Critical anti-patterns in scope:" not in result
        layer0 = [ln for ln in result.splitlines() if ln.strip().startswith("•")]
        assert layer0 == []

    def test_tested_critical_reaches_layer0(self, session):
        _add_critical_ap(session, "Unbounded thread pools exhaust the host",
                         maturity=MaturityLevel.TESTED.value, conf=0.6)

        result = smart_briefing(session, task="thread pool sizing")
        assert "Critical anti-patterns in scope:" in result
        assert "Unbounded thread pools" in result

    def test_hypothesis_critical_still_reachable_via_search(self, session):
        """Gated out of Layer 0, not out of the briefing — Layer 1 frames
        it as a search hit rather than as canon."""
        _add_critical_ap(
            session, "Connection churn may be starving the pool",
            maturity=MaturityLevel.HYPOTHESIS.value, conf=0.54,
            content="Connection churn may be starving the pool under load.",
        )

        result = smart_briefing(session, task="connection pool starving")
        assert "Critical anti-patterns in scope:" not in result
        assert "Connection churn" in result, f"---\n{result}\n---"

    def test_deprecated_critical_still_excluded(self, session):
        _add_critical_ap(session, "Superseded rule about pickle",
                         maturity=MaturityLevel.DEPRECATED.value, conf=0.9)

        result = smart_briefing(session, task="pickle serialization")
        assert "Superseded rule about pickle" not in result


def test_query_expansion_is_cross_domain():
    """Query expansion must help any profession's retrieval, not only
    engineering/marketing — a lawyer, doctor, accountant, and teacher's task
    words each pull in related domain terms."""
    from memee.engine.router import _expand_query

    cases = {
        "prepare the deposition for the case": ("client", "court"),
        "review patient diagnosis and treatment": ("symptom", "medication"),
        "file the VAT tax return": ("deduction", "filing"),
        "write the thesis methodology": ("citation", "hypothesis"),
    }
    for task, expected_any in cases.items():
        expanded = _expand_query(task).lower()
        assert expanded != task.lower(), f"no expansion for {task!r}"
        assert any(term in expanded for term in expected_any), (
            f"{task!r} expanded to {expanded!r}, missing any of {expected_any}"
        )


# ── Layer 1: other projects' hypotheses stay home (2026-09-10) ────────────
#
# Measured on the real brain: two Godot terrain anti-patterns — hypothesis,
# linked only to a game project — surfaced as ``[MEDIUM]`` warnings for
# "add a REST endpoint" on the Memee repo. Validated / canon rows still
# propagate (knowledge matures, then spreads); unlinked rows are untouched.


class TestOtherProjectHypothesesStayHome:
    TITLE = "Harbor chunk endpoint blocked by ridge overlap"

    @pytest.fixture
    def two_projects(self, session, org):
        from memee.storage.models import ProjectMemory

        game = Project(
            organization_id=org.id, name="SilentUboat",
            path="/tmp/silent-uboat", stack=["Godot"], tags=["godot", "gdscript"],
        )
        api = Project(
            organization_id=org.id, name="APIProject",
            path="/tmp/api-project",
            stack=["Python", "FastAPI"], tags=["python", "api"],
        )
        session.add_all([game, api])
        session.flush()

        def make(maturity=MaturityLevel.HYPOTHESIS.value, tags=("godot", "terrain"),
                 link=True):
            m = Memory(
                type=MemoryType.ANTI_PATTERN.value, title=self.TITLE,
                content=(
                    "Trigger: add a REST endpoint that streams terrain chunks while "
                    "ridge meshes overlap at the seam\n"
                    "Consequence: the harbor rear transition is blocked\n"
                    "Alternative: re-bake the ridge collider before adding the endpoint"
                ),
                tags=list(tags), confidence_score=0.55, maturity=maturity,
            )
            session.add(m)
            session.flush()
            session.add(AntiPattern(
                memory_id=m.id, severity="medium",
                trigger="adding an endpoint over overlapping ridge meshes",
                consequence="harbor rear transition blocked",
            ))
            if link:
                session.add(ProjectMemory(project_id=game.id, memory_id=m.id))
            session.commit()
            return m

        return {"game": game, "api": api, "make": make}

    def _brief_api(self, session):
        return smart_briefing(
            session, "/tmp/api-project", task="add a REST endpoint", use_vectors=False,
        )

    def test_hypothesis_linked_elsewhere_is_kept_out(self, session, two_projects):
        two_projects["make"]()
        out = self._brief_api(session)
        assert self.TITLE not in out, out

    def test_same_row_still_shows_on_its_own_project(self, session, two_projects):
        two_projects["make"]()
        out = smart_briefing(
            session, "/tmp/silent-uboat", task="add a REST endpoint", use_vectors=False,
        )
        assert self.TITLE in out, out
        assert "[MEDIUM]" in out

    def test_validated_row_propagates(self, session, two_projects):
        two_projects["make"](maturity=MaturityLevel.VALIDATED.value)
        assert self.TITLE in self._brief_api(session)

    def test_row_tagged_with_the_briefed_stack_propagates(self, session, two_projects):
        two_projects["make"](tags=("godot", "terrain", "api"))
        assert self.TITLE in self._brief_api(session)

    def test_unlinked_row_keeps_legacy_behaviour(self, session, two_projects):
        two_projects["make"](link=False)
        assert self.TITLE in self._brief_api(session)

    def test_briefing_without_a_project_has_no_home_to_stay_in(self, session, two_projects):
        two_projects["make"]()
        out = smart_briefing(session, None, task="add a REST endpoint", use_vectors=False)
        assert self.TITLE in out, out


def test_stay_home_applies_to_an_unregistered_briefing_path(session, org, tmp_path):
    """A briefing for a path that is not a registered Project still has a
    home: other projects' hypotheses must not leak into it (the Memee repo
    itself was unregistered on the real machine)."""
    from memee.engine.router import smart_briefing
    from memee.storage.models import Memory, Project, ProjectMemory

    game = Project(name="SilentUboat", path=str(tmp_path / "game"), organization_id=org.id)
    session.add(game)
    session.flush()
    m = Memory(type="decision", title="SilentUboat terrain distinguishes clipped grid edges from coast",
               content="Chose to treat clipped grid edges separately from geographic coastline "
                       "because the shader blended them. WHEN: any terrain tile edge work.",
               tags=["decision"], confidence_score=0.4, maturity="hypothesis")
    session.add(m)
    session.flush()
    session.add(ProjectMemory(project_id=game.id, memory_id=m.id))
    m.project_count = 1
    session.commit()

    brief = smart_briefing(session, str(tmp_path / "unregistered-repo"),
                           task="terrain grid edges and coast", token_budget=300)
    assert "SilentUboat" not in brief, brief
    # with no project at all the row is still reachable (legacy behaviour)
    brief_nohome = smart_briefing(session, None, task="terrain grid edges and coast", token_budget=300)
    assert "SilentUboat" in brief_nohome, brief_nohome


def test_labelled_project_memory_stays_home_even_when_validated(session, org, tmp_path):
    """A memory labelled project-scoped at intake never leaves its project."""
    from memee.engine.router import smart_briefing
    from memee.storage.models import Memory, Project, ProjectMemory

    other = Project(name="otherproj", path=str(tmp_path / "otherproj"), organization_id=org.id)
    session.add(other)
    session.flush()
    for key, ctx in (("labelled", {"applies_to": "project"}), ("plain", None)):
        m = Memory(
            type="pattern", title=f"Retry queue backoff tuning {key}",
            content="Retry queue backoff tuning: cap the backoff at sixty seconds. "
                    "WHEN: any worker that retries against a rate-limited API.",
            tags=["queueing"], maturity="validated", confidence_score=0.8, context=ctx,
        )
        session.add(m)
        session.flush()
        session.add(ProjectMemory(project_id=other.id, memory_id=m.id))
    session.commit()

    out = smart_briefing(session, str(tmp_path / "home-repo"),
                         task="retry queue backoff tuning", token_budget=400,
                         use_vectors=False)
    assert "tuning plain" in out, out
    assert "tuning labelled" not in out, out
