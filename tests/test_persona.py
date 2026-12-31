"""Portable AI persona — the priming document that makes a fresh agent work
like it knows you (idea #1)."""

from __future__ import annotations

from memee.engine.persona import build_persona
from memee.engine.profile import set_fact
from memee.storage.models import (
    MaturityLevel,
    Memory,
    MemoryType,
    Project,
    ProjectMemory,
)


def _canon(session, mtype, title, content, *, realm="professional", conf=0.9):
    session.add(Memory(
        type=mtype, title=title, content=content, tags=["a"],
        maturity=MaturityLevel.CANON.value, confidence_score=conf,
        validation_count=12, project_count=6, realm=realm,
    ))


def _seed(session):
    set_fact(session, "name", "Tom Hartmann, CEO of Brightside", pinned=True)
    set_fact(session, "working style", "concise, opinionated answers", pinned=True)
    _canon(session, MemoryType.PATTERN.value,
           "Always set a timeout on outbound HTTP", "avoid hung workers")
    _canon(session, MemoryType.DECISION.value,
           "Postgres over MySQL for services", "JSONB and concurrency")
    _canon(session, MemoryType.ANTI_PATTERN.value,
           "Never paste API keys into memory",
           "use the secret store; sk-ant-AAAABBBBCCCCDDDDEEEEFFFFGGGG inline is bad")
    _canon(session, MemoryType.PATTERN.value,
           "A personal cooking note", "my family's recipe", realm="personal")
    session.commit()


def test_persona_has_identity_principles_and_knowledge(session):
    _seed(session)
    doc = build_persona(session)
    assert "Tom Hartmann" in doc                      # name header from profile
    assert "## Who they are" in doc
    assert "## How they work" in doc and "Postgres" in doc   # decision
    assert "## What they know" in doc and "timeout" in doc   # canon pattern


def test_persona_withholds_personal_by_default(session):
    _seed(session)
    doc = build_persona(session)
    assert "cooking" not in doc, "personal-realm knowledge leaked into persona"


def test_persona_includes_personal_on_opt_in(session):
    _seed(session)
    doc = build_persona(session, include_personal=True)
    assert "cooking" in doc


def test_persona_redacts_secrets(session):
    _seed(session)
    doc = build_persona(session)
    assert "sk-ant-AAAA" not in doc
    assert "[REDACTED]" in doc


def test_persona_is_brain_scoped(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()
    session.add_all([
        Memory(type=MemoryType.PATTERN.value, title="Work canon rule here",
               content="work knowledge", tags=["a"], brain_id="work",
               maturity=MaturityLevel.CANON.value, confidence_score=0.9,
               validation_count=12, project_count=6),
        Memory(type=MemoryType.PATTERN.value, title="Home canon rule here",
               content="home knowledge", tags=["a"], brain_id="home",
               maturity=MaturityLevel.CANON.value, confidence_score=0.9,
               validation_count=12, project_count=6),
    ])
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    doc = build_persona(session)
    assert "Work canon rule" in doc
    assert "Home canon rule" not in doc, "persona leaked another brain"


def test_persona_respects_token_budget(session):
    _seed(session)
    # Many extra canon lessons; a tiny budget must trim knowledge, keep identity.
    for i in range(50):
        _canon(session, MemoryType.LESSON.value,
               f"Extra lesson number {i} with a fairly long descriptive title",
               "a body long enough to consume tokens " * 5)
    session.commit()

    from memee.engine.router import _count_tokens

    doc = build_persona(session, token_budget=300)
    assert _count_tokens(doc) <= 300 + 80  # small overhead for the footer
    assert "Tom Hartmann" in doc, "identity must survive a tight budget"


# ── Voice card (## How they write) ────────────────────────────────────────


def _seed_voice(session, *, realm="professional", rounds=3):
    """Enough of the user's own prose for the voice card to have signal."""
    from memee.engine.episodes import record_episode

    notes = [
        ("Nasadili jsme novou verzi", "Deploy proběhl v pořádku. Musíme ještě "
         "zkontrolovat logy. Nikdy nenasazuj v pátek."),
        ("Client call about the migration", "Short call. They want Postgres. "
         "We must ship by Friday. No excuses."),
        ("Refaktor fronty", "Fronta byla pomalá. Zvedli jsme batch size. "
         "Vždycky měř před optimalizací."),
        ("Reviewed the pricing deck", "Deck is fine. Numbers are wrong on "
         "slide four. Fix it. Then send it."),
        ("Schůzka s dodavatelem", "Dodavatel chce delší termín. Nesouhlasím. "
         "Musí dodat do konce měsíce."),
        ("Fixed the flaky test", "Test was racing on the clock. Freeze time. "
         "Never sleep in a test."),
        ("Rozpočet na další kvartál", "Rozpočet je hotový. Škrtli jsme "
         "cestovné. Musíme držet náklady dole."),
        ("Hiring loop feedback", "Candidate was strong. Slow on system "
         "design. We need a second opinion."),
        ("Kontrola smlouvy", "Smlouva má špatnou výpovědní lhůtu. Je třeba to "
         "opravit. Nikdy nepodepisuj bez právníka."),
        ("Shipped the batch size change", "Latency dropped. Throughput is up. "
         "Always measure before you optimise."),
    ]
    for r in range(rounds):
        for title, summary in notes:
            record_episode(
                session, f"{title} ({r + 1})", summary,
                realm=realm, commit=False,
            )
    session.commit()


def test_persona_omits_voice_without_enough_user_text(session):
    _seed(session)
    doc = build_persona(session)
    assert "## How they write" not in doc


def test_persona_renders_voice_with_enough_user_text(session):
    _seed(session)
    _seed_voice(session)
    doc = build_persona(session)
    assert "## How they write" in doc
    assert "Czech and English" in doc, doc
    # Identity still leads the document.
    assert doc.index("## Who they are") < doc.index("## How they write")


def test_persona_voice_llm_tier_is_opt_in(session, monkeypatch):
    _seed(session)
    _seed_voice(session)

    def boom(*a, **kw):  # pragma: no cover — must never be reached
        raise AssertionError("build_persona called the LLM without --llm")

    monkeypatch.setattr("memee.engine.llm_extract.chat_completion", boom)
    assert "## How they write" in build_persona(session)

    seen = {}

    def fake_chat(messages, **kwargs):
        seen["called"] = True
        return ("- Bilingual, Czech and English in one breath.\n"
                "- Very short sentences.\n"
                "- Instructs; never hedges.\n")

    monkeypatch.setattr("memee.engine.llm_extract.chat_completion", fake_chat)
    doc = build_persona(session, use_llm=True)
    assert seen.get("called")
    assert "Instructs; never hedges." in doc


def test_persona_voice_survives_a_tight_budget(session):
    _seed(session)
    _seed_voice(session)
    for i in range(50):
        _canon(session, MemoryType.LESSON.value,
               f"Extra lesson number {i} with a fairly long descriptive title",
               "a body long enough to consume tokens " * 5)
    session.commit()

    doc = build_persona(session, token_budget=300)
    assert "Tom Hartmann" in doc
    assert "## How they write" in doc, "voice must survive with identity"


# ── What they're on now ───────────────────────────────────────────────────


def test_persona_now_section_shows_context_pointer_not_body(session):
    from memee.engine.context_store import write_context

    _seed(session)
    write_context(
        session,
        "Finish the Postgres migration rollback plan",
        "SECRETBODYTEXT — the paragraph nobody should pay for in a persona",
    )
    doc = build_persona(session)
    assert "## What they're on now" in doc
    assert "Finish the Postgres migration rollback plan" in doc
    assert "SECRETBODYTEXT" not in doc, "context body leaked into the persona"
    assert "[ctx:" in doc


def test_persona_now_section_shows_recent_episode(session):
    from memee.engine.episodes import record_episode

    _seed(session)
    record_episode(session, "Shipped the invoicing rounding fix",
                   "clients stopped complaining", realm="professional")
    doc = build_persona(session)
    assert "## What they're on now" in doc
    assert "Shipped the invoicing rounding fix" in doc


def test_persona_now_section_withholds_personal_episodes(session):
    from memee.engine.episodes import record_episode

    _seed(session)
    record_episode(session, "Rodinná dovolená v Chorvatsku",
                   "bylo to fajn", realm="personal")
    doc = build_persona(session)
    assert "Chorvatsku" not in doc
    assert "Chorvatsku" in build_persona(session, include_personal=True)


def test_persona_now_section_omitted_when_empty(session):
    _seed(session)
    doc = build_persona(session)
    assert "## What they're on now" not in doc


def test_persona_now_section_is_capped(session):
    from memee.engine.episodes import record_episode

    _seed(session)
    for i in range(12):
        record_episode(session, f"Episode number {i} happened here",
                       "something", realm="professional", commit=False)
    session.commit()

    doc = build_persona(session)
    now = doc.split("## What they're on now", 1)[1].split("## ", 1)[0]
    assert len([ln for ln in now.splitlines() if ln.startswith("- ")]) <= 5


def test_persona_now_section_sits_between_identity_and_principles(session):
    from memee.engine.episodes import record_episode

    _seed(session)
    record_episode(session, "Shipped something worth mentioning",
                   "done", realm="professional")
    doc = build_persona(session)
    assert (doc.index("## Who they are")
            < doc.index("## What they're on now")
            < doc.index("## How they work"))


# ── Task routing ──────────────────────────────────────────────────────────


def _seed_routing(session):
    set_fact(session, "name", "Tom Hartmann, CEO of Brightside", pinned=True)
    session.add_all([
        Memory(type=MemoryType.PATTERN.value,
               title="Client emails open with the decision, not the context",
               content="busy readers skim; put the ask in the first line",
               tags=["writing"], maturity=MaturityLevel.CANON.value,
               confidence_score=0.9, validation_count=12, project_count=6),
        Memory(type=MemoryType.PATTERN.value,
               title="Borrowck fights signal an ownership design mistake",
               content="restructure ownership before reaching for lifetimes",
               tags=["rustlang"], maturity=MaturityLevel.CANON.value,
               confidence_score=0.95, validation_count=20, project_count=9),
    ])
    session.commit()


def test_persona_task_routes_knowledge(session):
    _seed_routing(session)

    doc = build_persona(session, task="draft a client email")
    assert "Client emails open with the decision" in doc
    assert "Borrowck" not in doc, "irrelevant knowledge survived task routing"

    other = build_persona(session, task="borrowck ownership lifetimes")
    assert "Borrowck" in other
    assert "Client emails open with the decision" not in other


def test_persona_task_keeps_identity_and_adds_focus(session):
    _seed_routing(session)
    doc = build_persona(session, task="draft a client email")
    assert "Tom Hartmann" in doc
    assert "## Who they are" in doc
    assert "**Focus:** draft a client email" in doc


def test_persona_without_task_has_no_focus_line_and_keeps_both(session):
    _seed_routing(session)
    doc = build_persona(session)
    assert "**Focus:**" not in doc
    assert "Client emails open with the decision" in doc
    assert "Borrowck" in doc


def test_persona_unmatched_task_falls_back_to_confidence(session):
    _seed_routing(session)
    doc = build_persona(session, task="xyzzyplughnothingmatchesthis")
    assert "Client emails open with the decision" in doc
    assert "Borrowck" in doc


def test_persona_task_routing_still_withholds_personal(session):
    _seed(session)
    # A task that names the personal memory almost verbatim: the realm filter,
    # not the ranker, is what has to keep it out.
    doc = build_persona(session, task="cooking note recipe")
    assert "A personal cooking note" not in doc, \
        "task routing bypassed the realm filter"
    assert "my family's recipe" not in doc
    assert "A personal cooking note" in build_persona(
        session, task="cooking note recipe", include_personal=True
    )


# ── Young brain: nothing at canon yet (seen live on a freshly imported brain) ──


def test_persona_falls_back_to_maturing_knowledge_on_a_young_brain(session):
    """A just-imported brain has only hypotheses. The persona must still prime
    the agent with the best current working knowledge — labelled as maturing —
    instead of an identity with empty principles and knowledge."""
    set_fact(session, "name", "Ondřej Hartmann", pinned=True)
    session.add_all([
        Memory(type=MemoryType.PATTERN.value, title="Contoso brand campaign notes",
               content="recurring across 89 conversations", tags=["contoso"],
               maturity=MaturityLevel.HYPOTHESIS.value, confidence_score=0.97),
        Memory(type=MemoryType.DECISION.value, title="Magenta for the Contoso launch",
               content="client wants magenta", tags=["contoso"],
               maturity=MaturityLevel.HYPOTHESIS.value, confidence_score=0.8),
    ])
    session.commit()

    doc = build_persona(session)
    assert "## What they know" in doc and "Contoso brand campaign" in doc
    # Honest about maturity — this is working knowledge, not proven canon.
    assert "still maturing" in doc
    # "How they work" is loaded into every session: an untested hypothesis is
    # not an operating principle. One honest line instead of padding.
    assert "Magenta" not in doc
    work = doc.split("## How they work", 1)[1].split("## ", 1)[0]
    assert "_No operating principles" in work
    assert not [ln for ln in work.splitlines() if ln.startswith("- ")]


def test_persona_hypothesis_principles_are_opt_in_and_labelled(session, monkeypatch):
    set_fact(session, "name", "Ondřej Hartmann", pinned=True)
    session.add(Memory(
        type=MemoryType.DECISION.value, title="Magenta for the launch visuals",
        content="client wants magenta", tags=["brand"],
        maturity=MaturityLevel.HYPOTHESIS.value, confidence_score=0.8,
    ))
    session.commit()
    monkeypatch.setenv("MEMEE_PERSONA_PRINCIPLES_MIN_MATURITY", "hypothesis")
    doc = build_persona(session)
    assert "Magenta" in doc
    assert "1 untested hypotheses" in doc


def test_persona_prefers_canon_over_hypotheses_when_both_exist(session):
    """The fallback only kicks in on an empty canon tier; a brain with any
    validated/canon rows keeps the proven ordering and label."""
    set_fact(session, "name", "Ondřej Hartmann", pinned=True)
    session.add_all([
        Memory(type=MemoryType.PATTERN.value, title="A proven canon rule here",
               content="validated widely", tags=["a"],
               maturity=MaturityLevel.CANON.value, confidence_score=0.9,
               validation_count=12, project_count=6),
        Memory(type=MemoryType.PATTERN.value, title="A shaky hypothesis here",
               content="just a hunch", tags=["a"],
               maturity=MaturityLevel.HYPOTHESIS.value, confidence_score=0.99),
    ])
    session.commit()
    doc = build_persona(session)
    assert "A proven canon rule" in doc
    assert "A shaky hypothesis" not in doc
    assert "most-proven first" in doc and "still maturing" not in doc


# ── project_path: stay-home filter on the young-brain fallback ─────────────
#
# Live-DB finding: a Godot/SilentUboat coding session's persona listed
# Contoso/WebTop100 PR-crisis playbooks under "How they work" — decisions and
# anti-patterns from a completely unrelated domain, still at HYPOTHESIS
# maturity, that only won the confidence-ordered fallback because nothing in
# the coding domain had matured to VALIDATED yet. ``project_path`` ports
# router.py's "other projects' hypotheses stay home" rule into persona's
# fallback branch.


def _mk_project(session, org, *, name, path=None, stack=None, tags=None):
    p = Project(
        organization_id=org.id, name=name, path=path or f"/tmp/{name}",
        stack=stack or [], tags=tags or [],
    )
    session.add(p)
    session.commit()
    return p


class TestPersonaProjectPathStayHome:

    def test_global_persona_leaves_out_a_project_linked_memory(self, session, org):
        """Without ``project_path`` the persona is global: a memory linked to
        one project only is that project's, whatever its confidence."""
        set_fact(session, "name", "Ondřej Hartmann", pinned=True)
        contoso = _mk_project(session, org, name="Contoso Brand")
        m = Memory(
            type=MemoryType.DECISION.value,
            title="WebTop100/Vitapack crisis response",
            content="Immediate transparent contact with organizers.",
            tags=["contoso", "pr"], maturity=MaturityLevel.HYPOTHESIS.value,
            confidence_score=0.99,
        )
        session.add(m)
        session.flush()
        session.add(ProjectMemory(project_id=contoso.id, memory_id=m.id))
        session.commit()

        doc = build_persona(session)
        assert "WebTop100" not in doc
        # ...and it does belong in that project's own persona.
        m.maturity = MaturityLevel.TESTED.value
        session.commit()
        assert "WebTop100" in build_persona(session, project_path=contoso.path)

    def test_project_path_excludes_another_projects_hypothesis(self, session, org):
        set_fact(session, "name", "Ondřej Hartmann", pinned=True)
        godot = _mk_project(session, org, name="SilentUboat", path="/repos/silentuboat")
        contoso = _mk_project(session, org, name="Contoso Brand", path="/repos/contoso")
        m = Memory(
            type=MemoryType.DECISION.value,
            title="WebTop100/Vitapack crisis response",
            content="Immediate transparent contact with organizers.",
            tags=["contoso", "pr"], maturity=MaturityLevel.HYPOTHESIS.value,
            confidence_score=0.99,
        )
        session.add(m)
        session.flush()
        session.add(ProjectMemory(project_id=contoso.id, memory_id=m.id))
        session.commit()

        doc = build_persona(session, project_path=godot.path)
        assert "WebTop100" not in doc

    def test_project_path_keeps_memory_linked_to_the_current_project(self, session, org):
        set_fact(session, "name", "Ondřej Hartmann", pinned=True)
        godot = _mk_project(session, org, name="SilentUboat", path="/repos/silentuboat")
        m = Memory(
            type=MemoryType.ANTI_PATTERN.value,
            title="SilentUboat camera QA: snap after frame_post_draw",
            content="process_frame is too early; screenshots show stale frames.",
            tags=["godot", "qa"], maturity=MaturityLevel.TESTED.value,
            confidence_score=0.99,
        )
        session.add(m)
        session.flush()
        session.add(ProjectMemory(project_id=godot.id, memory_id=m.id))
        session.commit()

        doc = build_persona(session, project_path=godot.path)
        assert "frame_post_draw" in doc

    def test_project_path_keeps_untied_memory(self, session, org):
        """A memory linked to NO project and naming none applies across
        projects — listed in every project's persona."""
        set_fact(session, "name", "Ondřej Hartmann", pinned=True)
        godot = _mk_project(session, org, name="SilentUboat", path="/repos/silentuboat")
        session.add(Memory(
            type=MemoryType.DECISION.value,
            title="A globally-recorded preference with no project link",
            content="Never recorded against any specific project.",
            tags=["general"], maturity=MaturityLevel.TESTED.value,
            confidence_score=0.99,
        ))
        session.commit()

        doc = build_persona(session, project_path=godot.path)
        assert "globally-recorded preference" in doc

    def test_project_path_keeps_vocab_matching_memory(self, session, org):
        """A memory linked to another project but sharing the home's
        stack/tag vocabulary still counts as relevant."""
        set_fact(session, "name", "Ondřej Hartmann", pinned=True)
        godot_home = _mk_project(
            session, org, name="SilentUboat", path="/repos/silentuboat",
            stack=["Godot"],
        )
        other = _mk_project(session, org, name="AnotherGodotGame", path="/repos/other")
        m = Memory(
            type=MemoryType.ANTI_PATTERN.value,
            title="Godot UI resize does not verify compact layout",
            content="A cross-project Godot lesson.",
            tags=["godot", "ui"], maturity=MaturityLevel.TESTED.value,
            confidence_score=0.99,
        )
        session.add(m)
        session.flush()
        session.add(ProjectMemory(project_id=other.id, memory_id=m.id))
        session.commit()

        doc = build_persona(session, project_path=godot_home.path)
        assert "compact layout" in doc

    def test_project_path_unregistered_still_filters(self, session, org):
        """Mirrors the router.py fix: a project path that isn't a
        registered Project is still a home to stay in."""
        set_fact(session, "name", "Ondřej Hartmann", pinned=True)
        contoso = _mk_project(session, org, name="Contoso Brand", path="/repos/contoso")
        m = Memory(
            type=MemoryType.DECISION.value,
            title="WebTop100/Vitapack crisis response",
            content="Immediate transparent contact with organizers.",
            tags=["contoso", "pr"], maturity=MaturityLevel.HYPOTHESIS.value,
            confidence_score=0.99,
        )
        session.add(m)
        session.flush()
        session.add(ProjectMemory(project_id=contoso.id, memory_id=m.id))
        session.commit()

        doc = build_persona(session, project_path="/repos/unregistered-memee-worktree")
        assert "WebTop100" not in doc

    def test_validated_memory_of_another_project_stays_out(self, session, org):
        """Maturity says how well established a memory is, not where it
        applies: a validated decision linked only to another project is still
        that project's (it may be validated *for* that project on the
        personal ladder), so another project's persona does not list it."""
        set_fact(session, "name", "Ondřej Hartmann", pinned=True)
        godot = _mk_project(session, org, name="SilentUboat", path="/repos/silentuboat")
        contoso = _mk_project(session, org, name="Contoso Brand", path="/repos/contoso")
        m = Memory(
            type=MemoryType.DECISION.value,
            title="Validated Contoso positioning decision",
            content="Matured across multiple projects.",
            tags=["contoso"], maturity=MaturityLevel.VALIDATED.value,
            confidence_score=0.9, validation_count=8, project_count=4,
        )
        session.add(m)
        session.flush()
        session.add(ProjectMemory(project_id=contoso.id, memory_id=m.id))
        session.commit()

        doc = build_persona(session, project_path=godot.path)
        assert "Validated Contoso positioning" not in doc
        assert "Validated Contoso positioning" in build_persona(
            session, project_path=contoso.path
        )
