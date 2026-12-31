"""Proactive insight brief — thinks, doesn't just list (idea #2)."""

from __future__ import annotations

from memee.engine.insight import format_insight, generate_insight
from memee.storage.models import (
    MaturityLevel,
    Memory,
    MemoryConnection,
    MemoryType,
)


def test_empty_memory_says_healthy(session):
    out = format_insight(generate_insight(session))
    assert "healthy" in out.lower()


def test_surfaces_a_failing_lesson(session):
    session.add(Memory(
        type=MemoryType.LESSON.value, title="Use library X for parsing",
        content="it broke repeatedly", tags=["x"],
        maturity=MaturityLevel.TESTED.value,
        validation_count=1, invalidation_count=5,
    ))
    session.commit()
    data = generate_insight(session)
    assert len(data["failing"]) == 1
    out = format_insight(data)
    assert "is failing" in out and "Use library X" in out
    assert "retire it" in out  # carries a recommendation


def test_surfaces_a_contradiction_pair(session):
    a = Memory(type=MemoryType.PATTERN.value, title="Always use a timeout",
               content="set timeouts", tags=["net"], has_conflict=True,
               maturity=MaturityLevel.CANON.value, confidence_score=0.9)
    b = Memory(type=MemoryType.ANTI_PATTERN.value, title="Never use a timeout here",
               content="no timeout", tags=["net"],
               maturity=MaturityLevel.CANON.value, confidence_score=0.8)
    session.add_all([a, b])
    session.flush()
    session.add(MemoryConnection(source_id=a.id, target_id=b.id,
                                 relationship_type="contradicts", strength=0.9))
    session.commit()

    data = generate_insight(session)
    assert len(data["contradictions"]) >= 1
    out = format_insight(data)
    assert "conflicts with existing canon" in out
    assert "Never use a timeout here" in out  # the counterparty is named


def test_surfaces_a_recurring_theme(session):
    for i in range(3):
        session.add(Memory(
            type=MemoryType.LESSON.value, title=f"Refactor note {i} here",
            content="did some refactor work", tags=["refactor"],
        ))
    session.commit()
    data = generate_insight(session)
    assert any(t["headline"].startswith("“refactor”") for t in data["themes"])


def test_insight_is_brain_scoped(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()
    # A failing lesson in each brain.
    for brain in ("work", "home"):
        session.add(Memory(
            type=MemoryType.LESSON.value, title=f"Failing {brain} lesson here",
            content="broke", tags=["x"], brain_id=brain,
            maturity=MaturityLevel.TESTED.value,
            validation_count=1, invalidation_count=5,
        ))
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    data = generate_insight(session)
    titles = {i["headline"] for i in data["failing"]}
    assert any("work" in t for t in titles)
    assert not any("home" in t for t in titles), "insight leaked another brain"


# ── LLM synthesis: connect the dots (mocked — never touches an endpoint) ──


def _failing_fixture(session):
    from memee.storage.models import MaturityLevel, Memory, MemoryType

    m = Memory(
        type=MemoryType.LESSON.value, title="Use library X for parsing",
        content="it broke repeatedly", tags=["x"],
        maturity=MaturityLevel.TESTED.value,
        validation_count=1, invalidation_count=5,
    )
    session.add(m)
    session.commit()
    return m


def test_synthesis_leads_the_brief(session, monkeypatch):
    from memee.engine import insight as ins

    _failing_fixture(session)
    monkeypatch.setattr(
        "memee.engine.llm_extract.chat_completion",
        lambda messages, **kw: "The parsing lesson and the recurring tag are "
                               "one problem. Fix the parser first.",
    )
    data = ins.generate_insight(session)
    narrative = ins.synthesize_insight(session, data)
    assert narrative and "one problem" in narrative

    out = ins.format_insight(data, narrative=narrative)
    assert "## The picture" in out
    # The narrative leads; the bullets are the evidence underneath it.
    assert out.index("The picture") < out.index("Failing lessons")


def test_synthesis_strips_thinking_and_fences(session, monkeypatch):
    from memee.engine import insight as ins

    _failing_fixture(session)
    monkeypatch.setattr(
        "memee.engine.llm_extract.chat_completion",
        lambda messages, **kw: "<think>hmm let me see</think>\n```\n"
                               "Everything points at the parser.\n```",
    )
    narrative = ins.synthesize_insight(session, ins.generate_insight(session))
    assert narrative == "Everything points at the parser."


def test_synthesis_falls_back_when_model_is_down(session, monkeypatch):
    from memee.engine import insight as ins
    from memee.engine.llm_extract import LLMError

    _failing_fixture(session)

    def _boom(messages, **kw):
        raise LLMError("endpoint unreachable")

    monkeypatch.setattr("memee.engine.llm_extract.chat_completion", _boom)
    data = ins.generate_insight(session)
    assert ins.synthesize_insight(session, data) is None
    # The brief still renders — exactly as it did before synthesis existed.
    out = ins.format_insight(data, narrative=None)
    assert "The picture" not in out
    assert "is failing" in out


def test_synthesis_falls_back_on_empty_reply(session, monkeypatch):
    from memee.engine import insight as ins

    _failing_fixture(session)
    monkeypatch.setattr(
        "memee.engine.llm_extract.chat_completion", lambda messages, **kw: "   "
    )
    assert ins.synthesize_insight(session, ins.generate_insight(session)) is None


def test_synthesis_kill_switch(session, monkeypatch):
    from memee.engine import insight as ins

    _failing_fixture(session)

    def _never(messages, **kw):  # pragma: no cover — must not be reached
        raise AssertionError("MEMEE_INSIGHT_LLM=0 still called the model")

    monkeypatch.setattr("memee.engine.llm_extract.chat_completion", _never)
    monkeypatch.setenv("MEMEE_INSIGHT_LLM", "0")
    assert ins.synthesize_insight(session, ins.generate_insight(session)) is None


def test_synthesis_skipped_when_nothing_to_say(session, monkeypatch):
    from memee.engine import insight as ins

    def _never(messages, **kw):  # pragma: no cover
        raise AssertionError("called the model with no signals")

    monkeypatch.setattr("memee.engine.llm_extract.chat_completion", _never)
    assert ins.synthesize_insight(session, ins.generate_insight(session)) is None


def test_signals_are_secret_redacted(session):
    from memee.engine import insight as ins
    from memee.storage.models import MaturityLevel, Memory, MemoryType

    session.add(Memory(
        type=MemoryType.LESSON.value,
        title="Token sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345 leaked here",
        content="never do this", tags=["x"],
        maturity=MaturityLevel.TESTED.value,
        validation_count=1, invalidation_count=5,
    ))
    session.commit()
    rendered = ins.render_signals(ins.generate_insight(session))
    assert "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345" not in rendered
    assert "REDACTED" in rendered


# ── ack / snooze: insight with a memory of what you already answered ──────


def test_ack_hides_the_item_and_records_impact(session):
    from memee.engine.impact import ImpactEvent, ImpactType
    from memee.engine.insight import ack, generate_insight

    m = _failing_fixture(session)
    assert len(generate_insight(session)["failing"]) == 1

    result = ack(session, m.id[:8])
    assert result["keys"] == [f"failing:{m.id}"]
    assert result["impacts"] == 1

    assert generate_insight(session)["failing"] == []
    # …but the underlying signal is untouched: it is hidden, not resolved.
    assert len(generate_insight(session, include_suppressed=True)["failing"]) == 1

    events = session.query(ImpactEvent).filter_by(memory_id=m.id).all()
    assert len(events) == 1
    assert events[0].impact_type == ImpactType.KNOWLEDGE_REUSED.value


def test_ack_accepts_the_full_key(session):
    from memee.engine.insight import ack, generate_insight

    m = _failing_fixture(session)
    ack(session, f"failing:{m.id}")
    assert generate_insight(session)["failing"] == []


def test_ack_of_unknown_hash_matches_nothing(session):
    from memee.engine.insight import ack
    from memee.storage.models import InsightEvent

    _failing_fixture(session)
    assert ack(session, "deadbeef")["keys"] == []
    assert session.query(InsightEvent).count() == 0


def test_snooze_hides_until_the_date(session):
    from datetime import datetime, timedelta, timezone

    from memee.engine.impact import ImpactEvent
    from memee.engine.insight import generate_insight, snooze, suppressed_keys
    from memee.storage.models import InsightEvent

    m = _failing_fixture(session)
    result = snooze(session, m.id[:8], days=3)
    assert result["keys"] == [f"failing:{m.id}"]
    assert generate_insight(session)["failing"] == []

    # A snooze is not an ack — no impact is recorded for "not now".
    assert session.query(ImpactEvent).count() == 0

    # Once the date passes, the item comes back on its own.
    row = session.query(InsightEvent).one()
    row.until = datetime.now(timezone.utc) - timedelta(days=1)
    session.commit()
    assert suppressed_keys(session) == set()
    assert len(generate_insight(session)["failing"]) == 1


def test_theme_can_be_acked_by_tag(session):
    from memee.engine.insight import ack, generate_insight
    from memee.storage.models import Memory, MemoryType

    for i in range(3):
        session.add(Memory(
            type=MemoryType.LESSON.value, title=f"Refactor note {i} here",
            content="did some refactor work", tags=["refactor"],
        ))
    session.commit()
    assert generate_insight(session)["themes"]

    result = ack(session, "refactor")
    assert result["keys"] == ["themes:refactor"]
    assert result["impacts"] == 0          # no memory behind a theme
    assert generate_insight(session)["themes"] == []


def test_ack_state_is_brain_scoped(session, monkeypatch):
    from memee.engine.insight import ack, generate_insight
    from memee.storage.brains import ensure_brain
    from memee.storage.models import MaturityLevel, Memory, MemoryType

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()
    ids = {}
    for brain in ("work", "home"):
        m = Memory(
            type=MemoryType.LESSON.value, title=f"Failing {brain} lesson here",
            content="broke", tags=["x"], brain_id=brain,
            maturity=MaturityLevel.TESTED.value,
            validation_count=1, invalidation_count=5,
        )
        session.add(m)
        session.flush()
        ids[brain] = m.id
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    ack(session, ids["work"][:8])
    assert generate_insight(session)["failing"] == []

    # The other brain never saw that ack — its own item still surfaces.
    monkeypatch.setenv("MEMEE_BRAIN", "home")
    assert len(generate_insight(session)["failing"]) == 1


def test_insight_cli_group_still_prints_the_brief(session):
    from click.testing import CliRunner

    from memee.cli import cli

    result = CliRunner().invoke(cli, ["insight", "--no-llm", "-d", "3"])
    assert result.exit_code == 0, result.output
    assert "Memee insight" in result.output


def test_recurring_themes_ignore_provenance_tags(session):
    """Import stamps every row with import / import:<src> / consolidated /
    background / profile — provenance, not subject. On a freshly imported brain
    these dominated the counts and surfaced as 'recurring themes' (seen live)."""
    from memee.storage.models import Memory, MemoryType

    for i in range(4):
        session.add(Memory(
            type=MemoryType.LESSON.value, title=f"Imported note {i} here",
            content="a body", tags=["import", "import:claude", "consolidated",
                                  "background", "profile", "contoso"],
        ))
    session.commit()
    themes = {t["slug"] for t in generate_insight(session)["themes"]}
    assert "contoso" in themes, themes
    assert not (themes & {"import", "import:claude", "consolidated",
                          "background", "profile"}), themes


def test_a_foreign_counterparty_is_never_quoted_in_the_brief(session, monkeypatch):
    """``contradicts`` edges carry no brain, so the counterparty lookup must.

    Without the scoped lookup the daily brief printed the private brain's
    memory TITLE into the work brain's brief.
    """
    from memee.engine import insight as ins
    from memee.storage.brains import ensure_brain
    from memee.storage.models import Memory, MemoryConnection

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    mine = Memory(type="pattern", brain_id="work", has_conflict=True,
                  title="Always use a timeout on outbound calls",
                  content="set timeouts everywhere", tags=["net"],
                  confidence_score=0.9)
    theirs = Memory(type="pattern", brain_id="home",
                    title="Private matter H-2291 must never time out",
                    content="the other brain's own rule", tags=["net"],
                    confidence_score=0.8)
    session.add_all([mine, theirs])
    session.flush()
    session.add(MemoryConnection(source_id=mine.id, target_id=theirs.id,
                                 relationship_type="contradicts", strength=0.9))
    session.commit()
    monkeypatch.setenv("MEMEE_BRAIN", "work")

    items = ins._unresolved_contradictions(session)
    assert len(items) == 1
    blob = " ".join(str(v) for v in items[0].values())
    assert "H-2291" not in blob
    assert items[0]["detail"] == "flagged as contradicting canon"
