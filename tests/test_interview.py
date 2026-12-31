"""Memee interviews you — one question, at most once a day, never a nag.

Half of these tests are about the *question*; the other half are about the
non-intrusion contract, which is the part that decides whether the feature
survives contact with a real operator.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from click.testing import CliRunner

from memee.engine import interview as iv
from memee.storage.models import (
    InterviewQuestion,
    MaturityLevel,
    Memory,
    MemoryConnection,
    MemoryType,
)


@pytest.fixture(autouse=True)
def _interview_env(monkeypatch):
    """Every test starts from the shipped defaults: on for the explicit
    command, one question a day, not quiet."""
    monkeypatch.delenv("MEMEE_INTERVIEW", raising=False)
    monkeypatch.delenv("MEMEE_INTERVIEW_MAX_PER_DAY", raising=False)
    monkeypatch.delenv("MEMEE_QUIET", raising=False)


def _contradiction(session):
    a = Memory(type=MemoryType.PATTERN.value, title="Always use a timeout",
               content="set timeouts on every outbound call", tags=["net"],
               has_conflict=True, maturity=MaturityLevel.CANON.value,
               confidence_score=0.9)
    b = Memory(type=MemoryType.ANTI_PATTERN.value,
               title="Never use a timeout here",
               content="the batch job must not time out", tags=["net"],
               maturity=MaturityLevel.CANON.value, confidence_score=0.8)
    session.add_all([a, b])
    session.flush()
    session.add(MemoryConnection(source_id=a.id, target_id=b.id,
                                 relationship_type="contradicts", strength=0.9))
    session.commit()
    return a, b


def _theme(session, tag="refactor", n=3):
    for i in range(n):
        session.add(Memory(
            type=MemoryType.LESSON.value, title=f"Refactor note {i} here",
            content="did some refactor work on the payment module", tags=[tag],
        ))
    session.commit()


def _old_confident(session, title="Postgres connections are pooled per worker"):
    old = datetime.now(timezone.utc) - timedelta(days=200)
    m = Memory(type=MemoryType.PATTERN.value, title=title,
               content="one pool per worker process, never per request",
               tags=["db"], confidence_score=0.92,
               maturity=MaturityLevel.CANON.value, created_at=old)
    session.add(m)
    session.commit()
    return m


# ── Question selection ────────────────────────────────────────────────────


def test_nothing_worth_asking_on_an_empty_brain(session):
    assert iv.next_question(session) is None


def test_contradiction_becomes_the_question(session):
    a, b = _contradiction(session)
    q = iv.next_question(session)
    assert q is not None
    assert q["kind"] == iv.KIND_CONTRADICTION
    assert a.title in q["question"] and b.title in q["question"]
    assert q["question"].startswith("Which holds:")


def test_theme_without_a_decision_becomes_the_question(session):
    _theme(session)
    q = iv.next_question(session)
    assert q is not None
    assert q["kind"] == iv.KIND_THEME
    assert "refactor" in q["question"]
    assert q["key"] == "theme:refactor"


def test_theme_with_an_existing_decision_is_not_asked(session):
    _theme(session)
    session.add(Memory(
        type=MemoryType.DECISION.value,
        title="Decision on refactor: extract the payment module first",
        content="we extract the payment module before touching billing",
        tags=["refactor"],
    ))
    session.commit()
    assert iv.next_question(session) is None


def test_contradiction_outranks_a_theme(session):
    _theme(session)
    _contradiction(session)
    q = iv.next_question(session)
    assert q["kind"] == iv.KIND_CONTRADICTION


def test_still_true_question_for_an_old_unverified_memory(session):
    m = _old_confident(session)
    q = iv.next_question(session)
    assert q is not None
    assert q["kind"] == iv.KIND_STILL_TRUE
    assert q["memory_ref"] == m.id
    assert q["question"].startswith("Still true:")


def test_fresh_memory_is_not_asked_about(session):
    session.add(Memory(type=MemoryType.PATTERN.value,
                       title="Freshly recorded pattern here",
                       content="written moments ago", tags=["db"],
                       confidence_score=0.95))
    session.commit()
    assert iv.next_question(session) is None


# ── The non-intrusion contract ────────────────────────────────────────────


def test_at_most_one_question_per_day(session):
    _theme(session)
    _contradiction(session)
    first = iv.next_question(session)
    assert first is not None
    iv.skip(session, first["key"])          # dismissed → the day is spent
    assert iv.next_question(session) is None


def test_max_per_day_is_configurable(session, monkeypatch):
    monkeypatch.setenv("MEMEE_INTERVIEW_MAX_PER_DAY", "2")
    _theme(session)
    _contradiction(session)
    first = iv.next_question(session)
    iv.skip(session, first["key"])
    second = iv.next_question(session)
    assert second is not None and second["key"] != first["key"]
    iv.skip(session, second["key"])
    assert iv.next_question(session) is None


def test_an_open_question_is_re_shown_not_replaced(session):
    _contradiction(session)
    first = iv.next_question(session)
    again = iv.next_question(session)
    assert again["key"] == first["key"]
    assert session.query(InterviewQuestion).count() == 1


def test_a_skipped_question_is_never_asked_again(session, monkeypatch):
    _theme(session)
    q = iv.next_question(session)
    iv.skip(session, q["key"])
    # A new day: the daily cap is gone, but the skip is forever.
    row = session.query(InterviewQuestion).one()
    row.asked_at = datetime.now(timezone.utc) - timedelta(days=3)
    session.commit()
    assert iv.next_question(session) is None


def test_snooze_hides_the_question_until_its_date(session):
    _theme(session)
    q = iv.next_question(session)
    iv.snooze(session, q["key"], days=7)
    row = session.query(InterviewQuestion).one()
    row.asked_at = datetime.now(timezone.utc) - timedelta(days=3)
    session.commit()
    assert iv.next_question(session) is None

    # …and comes back once the snooze has expired.
    row = session.query(InterviewQuestion).one()
    row.until = datetime.now(timezone.utc) - timedelta(days=1)
    session.commit()
    again = iv.next_question(session)
    assert again is not None and again["key"] == q["key"]


def test_reset_skips_is_explicit_and_brings_them_back(session):
    _theme(session)
    q = iv.next_question(session)
    iv.skip(session, q["key"])
    assert iv.reset_skips(session) == 1
    assert iv.next_question(session) is not None


def test_disabled_by_env(session, monkeypatch):
    _contradiction(session)
    monkeypatch.setenv("MEMEE_INTERVIEW", "0")
    assert iv.enabled() is False
    assert iv.next_question(session) is None


def test_quiet_silences_the_interview(session, monkeypatch):
    _contradiction(session)
    monkeypatch.setenv("MEMEE_QUIET", "1")
    assert iv.next_question(session) is None
    assert session.query(InterviewQuestion).count() == 0


def test_state_is_brain_scoped(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()
    for brain in ("work", "home"):
        for i in range(3):
            session.add(Memory(
                type=MemoryType.LESSON.value,
                title=f"{brain} refactor note {i} here",
                content="did some refactor work on the payment module",
                tags=[f"{brain}-topic"], brain_id=brain,
            ))
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    q_work = iv.next_question(session)
    assert q_work is not None and "work-topic" in q_work["question"]
    iv.skip(session, q_work["key"])

    # The other brain has its own budget and its own skips.
    monkeypatch.setenv("MEMEE_BRAIN", "home")
    q_home = iv.next_question(session)
    assert q_home is not None and "home-topic" in q_home["question"]
    assert iv.suppressed_keys(session) == set()  # work's skip did not leak


# ── Answers land through the proper write paths ───────────────────────────


def test_theme_answer_records_a_decision_visible_in_search(session):
    _theme(session)
    q = iv.next_question(session)
    result = iv.answer(
        session, q["key"],
        "We standardised on extracting the payment module first, because "
        "billing depends on it and every refactor kept stalling there.",
    )
    assert result["status"] == "recorded"

    memory = session.get(Memory, result["memory_id"])
    assert memory.type == MemoryType.DECISION.value
    assert "refactor" in memory.tags
    assert memory.decision is not None          # the Decision row was written
    assert memory.quality_score is not None     # went through the quality gate

    from memee.engine.search import search_memories
    hits = search_memories(session, "payment module extraction", limit=10)
    assert any(h["memory"].id == memory.id for h in hits)

    row = session.query(InterviewQuestion).one()
    assert row.status == iv.STATUS_ANSWERED
    assert row.answered_memory_id == memory.id


def test_a_too_short_answer_is_rejected_and_the_question_survives(session):
    _theme(session)
    q = iv.next_question(session)
    result = iv.answer(session, q["key"], "dunno")
    assert result["status"] == "rejected"
    assert result["issues"]

    row = session.query(InterviewQuestion).one()
    assert row.status == iv.STATUS_ASKED          # not lost
    assert session.query(Memory).filter(
        Memory.type == MemoryType.DECISION.value
    ).count() == 0
    # …and it is still the question on the table.
    assert iv.next_question(session)["key"] == q["key"]


def test_contradiction_answer_validates_the_winner(session):
    a, b = _contradiction(session)
    q = iv.next_question(session)
    before_win = float(a.confidence_score)
    before_lose = float(b.confidence_score)

    result = iv.answer(session, q["key"], "Always use a timeout")
    assert result["status"] == "settled"
    assert result["winner"] == a.title

    session.refresh(a)
    session.refresh(b)
    # Positive evidence for the winner, negative for the loser — through the
    # existing Beta posterior, not a bespoke nudge. Asserted on the confidence
    # itself rather than on raw α/β: a memory that arrived with a confidence
    # and no counted history has its prior seeded from that confidence, so the
    # shapes do not start at the uniform (1, 1).
    assert float(a.confidence_score) > before_win
    assert float(b.confidence_score) < before_lose
    assert a.has_conflict is False
    assert a.last_validated_at is not None


def test_contradiction_answer_that_names_neither_stays_open(session):
    _contradiction(session)
    q = iv.next_question(session)
    result = iv.answer(session, q["key"], "hmm")
    assert result["status"] == "ambiguous"
    assert session.query(InterviewQuestion).one().status == iv.STATUS_ASKED


def test_still_true_yes_and_no(session):
    m = _old_confident(session)
    q = iv.next_question(session)
    before = float(m.confidence_score)
    assert iv.answer(session, q["key"], "yes")["status"] == "confirmed"
    session.refresh(m)
    assert float(m.confidence_score) >= before     # soft validation
    assert m.last_validated_at is not None

    # A second, independent memory answered "no".
    other = _old_confident(session, title="Redis is our only cache layer here")
    session.query(InterviewQuestion).delete()   # free today's slot for the test
    session.commit()
    q2 = iv.next_question(session)
    assert q2["memory_ref"] == other.id
    before2 = float(other.confidence_score)
    assert iv.answer(session, q2["key"], "no")["status"] == "invalidated"
    session.refresh(other)
    assert float(other.confidence_score) < before2  # soft invalidation


def test_answering_an_unknown_key_is_a_clean_no_op(session):
    assert iv.answer(session, "theme:nope", "whatever")["status"] == "unknown"


# ── CLI ───────────────────────────────────────────────────────────────────


@pytest.fixture
def cli_session(tmp_path, monkeypatch):
    """A DB the CLI's own ``init_db()`` will reach.

    ``memee.config.settings`` is a singleton built at import time, so setting
    ``MEMEE_DB_PATH`` alone does not redirect a CLI invocation — the settings
    object has to be swapped too (same trick as tests/test_memee_cite.py),
    here through monkeypatch so it is restored afterwards.
    """
    from memee import config

    db_path = tmp_path / "interview_cli.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "settings", config.Settings(db_path=db_path))

    from memee.storage.database import get_session, init_db

    s = get_session(init_db())
    yield s
    s.close()


def _cli():
    from memee.cli import cli
    return cli


def test_cli_says_nothing_worth_asking(cli_session):
    result = CliRunner().invoke(_cli(), ["interview"])
    assert result.exit_code == 0
    assert "Nothing worth asking today" in result.output


def test_cli_skip_via_piped_input(cli_session):
    _theme(cli_session)
    result = CliRunner().invoke(_cli(), ["interview"], input="skip\n")
    assert result.exit_code == 0, result.output
    assert "refactor" in result.output
    assert "never ask that again" in result.output


def test_cli_empty_enter_is_later(cli_session):
    _theme(cli_session)
    result = CliRunner().invoke(_cli(), ["interview"], input="\n")
    assert result.exit_code == 0, result.output
    assert "Later" in result.output


def test_cli_non_interactive_stdin_does_not_block(cli_session):
    """No stdin at all (CI, a pipe with nothing behind it): print and leave."""
    _theme(cli_session)
    result = CliRunner().invoke(_cli(), ["interview"], input="")
    assert result.exit_code == 0, result.output
    assert "refactor" in result.output
    row = cli_session.query(InterviewQuestion).one()
    assert row.status == iv.STATUS_ASKED     # still open for a human


def test_cli_answer_flag_records_a_decision(cli_session):
    _theme(cli_session)
    result = CliRunner().invoke(_cli(), [
        "interview", "--answer",
        "We extract the payment module first because billing depends on it "
        "and every refactor stalls there otherwise.",
    ])
    assert result.exit_code == 0, result.output
    assert "Recorded as a decision" in result.output
    assert cli_session.query(Memory).filter(
        Memory.type == MemoryType.DECISION.value
    ).count() == 1


def test_cli_yes_flag_answers_a_still_true_question(cli_session):
    _old_confident(cli_session)
    result = CliRunner().invoke(_cli(), ["interview", "--yes"])
    assert result.exit_code == 0, result.output
    assert "Confirmed" in result.output


def test_cli_list_shows_state(cli_session):
    _theme(cli_session)
    CliRunner().invoke(_cli(), ["interview"], input="skip\n")
    result = CliRunner().invoke(_cli(), ["interview", "--list"])
    assert result.exit_code == 0, result.output
    assert "Asked today: 1/1" in result.output
    assert "Skipped" in result.output


def test_cli_reset_skips(cli_session):
    _theme(cli_session)
    CliRunner().invoke(_cli(), ["interview"], input="skip\n")
    result = CliRunner().invoke(_cli(), ["interview", "--reset-skips"])
    assert "Cleared 1 skipped question" in result.output


def test_cli_disabled_prints_why(cli_session, monkeypatch):
    _contradiction(cli_session)
    monkeypatch.setenv("MEMEE_INTERVIEW", "0")
    result = CliRunner().invoke(_cli(), ["interview"])
    assert result.exit_code == 0
    assert "MEMEE_INTERVIEW=0" in result.output


def test_cli_quiet_asks_nothing(cli_session, monkeypatch):
    _contradiction(cli_session)
    monkeypatch.setenv("MEMEE_QUIET", "1")
    result = CliRunner().invoke(_cli(), ["interview"])
    assert result.exit_code == 0
    assert "Which holds" not in result.output
    assert "Nothing worth asking" not in result.output
    assert cli_session.query(InterviewQuestion).count() == 0


# ── The insight teaser: opt-in only ───────────────────────────────────────


def test_insight_line_is_silent_by_default(session):
    _contradiction(session)
    assert iv.insight_line(session) is None
    assert session.query(InterviewQuestion).count() == 0


def test_insight_line_appears_with_the_flag(session, monkeypatch):
    _contradiction(session)
    monkeypatch.setenv("MEMEE_INTERVIEW", "1")
    line = iv.insight_line(session)
    assert line and line.startswith("One question for you:")
    assert "memee interview" in line


def test_insight_cli_only_asks_when_opted_in(cli_session, monkeypatch):
    _contradiction(cli_session)
    runner = CliRunner()
    plain = runner.invoke(_cli(), ["insight", "--no-llm"])
    assert plain.exit_code == 0, plain.output
    assert "One question for you" not in plain.output

    monkeypatch.setenv("MEMEE_INTERVIEW", "1")
    opted = runner.invoke(_cli(), ["insight", "--no-llm"])
    assert "One question for you" in opted.output


# ── A question never reaches across a brain (HIGH-2) ─────────────────────


def _cross_brain_contradiction(session, monkeypatch):
    """A ``contradicts`` edge whose counterparty lives in another brain.

    Edges carry no brain of their own, so this shape is reachable naturally —
    it is exactly what an unscoped dedup/contradiction scan used to create.
    """
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()

    mine = Memory(type=MemoryType.PATTERN.value,
                  title="Always use a timeout", brain_id="work",
                  content="set timeouts on every outbound call", tags=["net"],
                  has_conflict=True, maturity=MaturityLevel.CANON.value,
                  confidence_score=0.9)
    theirs = Memory(type=MemoryType.ANTI_PATTERN.value, brain_id="home",
                    title="Never time out the private dialysis batch",
                    content="the private brain's own rule", tags=["net"],
                    maturity=MaturityLevel.CANON.value, confidence_score=0.8)
    session.add_all([mine, theirs])
    session.flush()
    session.add(MemoryConnection(source_id=mine.id, target_id=theirs.id,
                                 relationship_type="contradicts", strength=0.9))
    session.commit()
    monkeypatch.setenv("MEMEE_BRAIN", "work")
    return mine, theirs


def test_a_contradiction_with_a_foreign_counterparty_is_not_asked(
        session, monkeypatch):
    mine, theirs = _cross_brain_contradiction(session, monkeypatch)
    q = iv.next_question(session)
    # Either nothing is asked, or something else is — but never a question
    # quoting the other brain's title.
    if q is not None:
        assert q["kind"] != iv.KIND_CONTRADICTION
    assert theirs.title not in ((q or {}).get("question") or "")


def test_settling_refuses_when_a_side_is_out_of_scope(session, monkeypatch):
    from datetime import datetime, timezone

    mine, theirs = _cross_brain_contradiction(session, monkeypatch)
    a, b = sorted((mine.id, theirs.id))
    row = InterviewQuestion(
        key=f"{iv.KIND_CONTRADICTION}:{a}:{b}",
        question="Which holds?", kind=iv.KIND_CONTRADICTION,
        memory_ref=a, status=iv.STATUS_ASKED, brain_id="work",
        asked_at=datetime.now(timezone.utc),
    )
    session.add(row)
    session.commit()
    before = (float(mine.alpha or 1.0), float(theirs.beta or 1.0),
              mine.has_conflict)

    result = iv.answer(session, row.key, "Always use a timeout")
    assert result["status"] == "unavailable"

    session.refresh(mine)
    session.refresh(theirs)
    assert (float(mine.alpha or 1.0), float(theirs.beta or 1.0),
            mine.has_conflict) == before
    assert session.query(InterviewQuestion).one().status == iv.STATUS_ASKED


def test_still_true_refuses_a_memory_from_another_brain(session, monkeypatch):
    from datetime import datetime, timezone

    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    foreign = Memory(type=MemoryType.PATTERN.value, brain_id="home",
                     title="The private brain's own standing rule",
                     content="nobody else may validate this", tags=["x"],
                     confidence_score=0.9)
    session.add(foreign)
    session.commit()
    before = float(foreign.confidence_score)

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    row = InterviewQuestion(
        key=f"{iv.KIND_STILL_TRUE}:{foreign.id}", question="Still true?",
        kind=iv.KIND_STILL_TRUE, memory_ref=foreign.id,
        status=iv.STATUS_ASKED, brain_id="work",
        asked_at=datetime.now(timezone.utc),
    )
    session.add(row)
    session.commit()

    assert iv.answer(session, row.key, "yes")["status"] == "unavailable"
    session.refresh(foreign)
    assert float(foreign.confidence_score) == before
    assert session.query(InterviewQuestion).one().status == iv.STATUS_ASKED


# ── One stray character must not settle a contradiction (MEDIUM-HIGH-3) ──


@pytest.mark.parametrize("stray", ["y", "w", "l", "a", "b", "?"])
def test_a_single_character_never_settles_a_contradiction(session, stray):
    a, b = _contradiction(session)
    q = iv.next_question(session)
    before = (float(a.confidence_score), float(b.confidence_score),
              a.has_conflict)

    result = iv.answer(session, q["key"], stray)
    assert result["status"] == "ambiguous"

    session.refresh(a)
    session.refresh(b)
    assert (float(a.confidence_score), float(b.confidence_score),
            a.has_conflict) == before
    assert session.query(InterviewQuestion).one().status == iv.STATUS_ASKED


def test_a_word_unique_to_one_title_settles_it(session):
    a, _b = _contradiction(session)
    q = iv.next_question(session)
    result = iv.answer(session, q["key"], "always")
    assert result["status"] == "settled"
    assert result["winner"] == a.title


def test_the_ordinal_shortcuts_still_work(session):
    a, b = _contradiction(session)
    q = iv.next_question(session)
    # The pair is keyed order-independently, so "2" means whichever title the
    # question printed second.
    second = a.title if q["question"].index(a.title) > q["question"].index(b.title) else b.title
    assert iv.answer(session, q["key"], "2")["winner"] == second


# ── A blank answer is never an exception (LOW-7) ─────────────────────────


@pytest.mark.parametrize("blank", ["", "   ", "\n", None])
def test_a_blank_answer_is_rejected_not_raised(session, blank):
    _theme(session)
    q = iv.next_question(session)
    result = iv.answer(session, q["key"], blank)
    assert result["status"] == "rejected"
    assert result["issues"]
    assert session.query(InterviewQuestion).one().status == iv.STATUS_ASKED
    assert session.query(Memory).filter(
        Memory.type == MemoryType.DECISION.value).count() == 0


# ── --skip acts on an open question, never mints one (LOW-8) ─────────────


def test_cli_skip_flag_without_an_open_question_writes_nothing(cli_session):
    _theme(cli_session)
    result = CliRunner().invoke(_cli(), ["interview", "--skip"])
    assert result.exit_code == 0, result.output
    assert "No open question to skip." in result.output
    assert cli_session.query(InterviewQuestion).count() == 0
    # …and the question is still available to be asked properly.
    assert iv.next_question(cli_session) is not None


def test_cli_skip_flag_dismisses_the_open_question(cli_session):
    _theme(cli_session)
    CliRunner().invoke(_cli(), ["interview"], input="")     # shown, still open
    result = CliRunner().invoke(_cli(), ["interview", "--skip"])
    assert "never ask that again" in result.output
    assert cli_session.query(InterviewQuestion).one().status == iv.STATUS_SKIPPED


# ── A reset does not refill the daily budget (LOW-9) ─────────────────────


def test_reset_skips_does_not_refill_todays_budget(session):
    _theme(session)
    _contradiction(session)
    first = iv.next_question(session)
    asked_at = session.query(InterviewQuestion).one().asked_at
    iv.skip(session, first["key"])
    assert iv.reset_skips(session) == 1

    # The row SURVIVES the reset, carrying the ``asked_at`` the daily budget
    # counts — deleting it made every reset hand out a fresh question.
    row = session.query(InterviewQuestion).one()
    assert row.key == first["key"]
    assert row.asked_at == asked_at
    assert row.status == iv.STATUS_ASKED          # back on the table
    assert iv._asked_today(session) == 1          # …and today is still spent

    again = iv.next_question(session)
    assert again is not None and again["key"] == first["key"]
    assert session.query(InterviewQuestion).count() == 1


def test_reset_skips_deletes_older_skips(session):
    _theme(session)
    q = iv.next_question(session)
    iv.skip(session, q["key"])
    row = session.query(InterviewQuestion).one()
    row.asked_at = datetime.now(timezone.utc) - timedelta(days=3)
    session.commit()

    assert iv.reset_skips(session) == 1
    assert session.query(InterviewQuestion).count() == 0
    assert iv.next_question(session)["key"] == q["key"]


# ── The day is the operator's day, not UTC's (LOW-10) ────────────────────


def test_daily_budget_buckets_by_local_midnight(session):
    from datetime import timezone as _tz

    local = _tz(timedelta(hours=2))                 # the operator is at UTC+2
    now = datetime(2026, 1, 2, 0, 30, tzinfo=local)  # 00:30 local, 22:30 UTC
    _theme(session)
    q = iv.next_question(session)

    # Asked at 01:00 local (23:00 UTC the previous UTC day) — the same LOCAL
    # day as ``now``, so the budget is spent. Under UTC bucketing this counted
    # as yesterday and handed the operator a second question at 00:30.
    row = session.query(InterviewQuestion).one()
    row.asked_at = datetime(2026, 1, 1, 23, 0, tzinfo=_tz.utc)
    session.commit()
    assert iv._asked_today(session, now=now) == 1
    assert iv._day_start(now) == datetime(2026, 1, 2, 0, 0, tzinfo=local)

    # …and something genuinely from the previous local day does not count.
    row = session.query(InterviewQuestion).one()
    row.asked_at = datetime(2026, 1, 1, 12, 0, tzinfo=_tz.utc)
    session.commit()
    assert iv._asked_today(session, now=now) == 0
    assert q is not None


# ── A snooze cycle updates its row, it does not grow the table (LOW-11) ──


def test_re_asking_after_a_snooze_reuses_the_row(session):
    _theme(session)
    q = iv.next_question(session)
    for _ in range(3):
        iv.snooze(session, q["key"], days=7)
        row = session.query(InterviewQuestion).one()
        row.until = datetime.now(timezone.utc) - timedelta(days=1)   # expired
        row.asked_at = datetime.now(timezone.utc) - timedelta(days=8)
        session.commit()
        again = iv.next_question(session)
        assert again["key"] == q["key"]
        assert session.query(InterviewQuestion).filter(
            InterviewQuestion.key == q["key"]).count() == 1
    assert session.query(InterviewQuestion).count() == 1
