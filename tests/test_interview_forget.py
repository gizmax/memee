"""The ``forget`` interview question — negative evidence, asked once.

"Memee showed you this N times and nothing ever used it. Forget it?" The
candidate predicate is the whole feature: every positive signal Memee records
(acceptance, citation, implicit credit, application, validation) must veto
the question, and the rows that are shown *by design* (canon, authoritative,
critical anti-patterns) must never be asked about — being shown says nothing
about them.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from memee.engine import interview as iv
from memee.engine.telemetry import BRIEFING_MARKER
from memee.storage.audit import ACTION_DEPRECATE, ACTION_VALIDATE, log_event
from memee.storage.models import (
    AntiPattern,
    AuditEvent,
    InterviewQuestion,
    MaturityLevel,
    Memory,
    MemoryType,
    SearchEvent,
    SearchRankingSnapshot,
    Severity,
)


@pytest.fixture(autouse=True)
def _interview_env(monkeypatch):
    for name in ("MEMEE_INTERVIEW", "MEMEE_INTERVIEW_MAX_PER_DAY", "MEMEE_QUIET",
                 "MEMEE_FORGET_WINDOW_DAYS", "MEMEE_FORGET_MIN_SHOWN"):
        monkeypatch.delenv(name, raising=False)


# ── Fixtures ──────────────────────────────────────────────────────────────


def _memory(session, title="Use exponential backoff on the flaky uploader",
            **kw):
    kw.setdefault("type", MemoryType.PATTERN.value)
    kw.setdefault("content", "retry the upload with jittered backoff, "
                             "never a tight loop")
    kw.setdefault("tags", ["upload"])
    kw.setdefault("confidence_score", 0.55)
    m = Memory(title=title, **kw)
    session.add(m)
    session.commit()
    return m


def _shown(session, memory, n=6, *, days_ago=1, now=None,
           accepted_on: int | None = None):
    """``n`` briefing events that showed ``memory`` ``days_ago`` days ago.
    ``accepted_on`` marks the k-th event as accepted (search_feedback)."""
    now = now or datetime.now(timezone.utc)
    when = now - timedelta(days=days_ago)
    for i in range(n):
        ev = SearchEvent(
            query_text=f"task {i}", returned_count=1, latency_ms=0.0,
            ranker_version=BRIEFING_MARKER, created_at=when,
            accepted_memory_id=memory.id if accepted_on == i else None,
        )
        session.add(ev)
        session.flush()
        session.add(SearchRankingSnapshot(event_id=ev.id, memory_id=memory.id,
                                          rank=0))
    session.commit()


def _forget_q(session):
    q = iv.next_question(session)
    assert q is not None and q["kind"] == iv.KIND_FORGET, q
    return q


# ── Candidate predicate ───────────────────────────────────────────────────


def test_shown_six_times_and_never_used_is_asked_about(session):
    m = _memory(session)
    _shown(session, m, 6)
    q = _forget_q(session)
    assert q["key"] == f"forget:{m.id}"
    assert q["memory"] == {"id": m.id, "title": m.title}
    assert q["text"] == q["question"]
    assert m.title in q["text"] and "6×" in q["text"] and "30 days" in q["text"]
    assert q["options"] == ["forget", "keep", "later"]
    assert "forget" in q["hint"] and "keep" in q["hint"]


def test_below_the_shown_threshold_is_not_asked(session):
    m = _memory(session)
    _shown(session, m, 4)
    assert iv.next_question(session) is None


def test_threshold_is_tunable(session, monkeypatch):
    monkeypatch.setenv("MEMEE_FORGET_MIN_SHOWN", "3")
    m = _memory(session)
    _shown(session, m, 3)
    assert _forget_q(session)["memory"]["id"] == m.id


def test_shown_six_times_but_cited_once_is_not_a_candidate(session):
    """``memee cite --confirm`` logs an audit ``validate`` row and stamps
    ``last_applied_at`` — either alone must veto the question."""
    m = _memory(session)
    _shown(session, m, 6)
    # Only the audit trail, so the test proves that exclusion by itself.
    log_event(session, ACTION_VALIDATE, m, commit=True)
    assert iv.next_question(session) is None


def test_applied_inside_the_window_is_not_a_candidate(session):
    m = _memory(session)
    m.application_count = 1
    m.last_applied_at = datetime.now(timezone.utc) - timedelta(days=2)
    session.commit()
    _shown(session, m, 6)
    assert iv.next_question(session) is None


def test_applied_before_the_window_still_counts_as_unused(session):
    """"In that window" — an application 6 months ago says nothing about the
    30 days in which the briefing kept showing it for nothing."""
    m = _memory(session)
    m.application_count = 3
    m.last_applied_at = datetime.now(timezone.utc) - timedelta(days=180)
    session.commit()
    _shown(session, m, 6)
    assert _forget_q(session)["memory"]["id"] == m.id


def test_accepted_via_search_feedback_is_not_a_candidate(session):
    m = _memory(session)
    _shown(session, m, 6, accepted_on=2)
    assert iv.next_question(session) is None


def test_validated_inside_the_window_is_not_a_candidate(session):
    m = _memory(session)
    m.last_validated_at = datetime.now(timezone.utc) - timedelta(days=3)
    session.commit()
    _shown(session, m, 6)
    assert iv.next_question(session) is None


def test_shown_forty_days_ago_is_outside_the_window(session):
    m = _memory(session)
    _shown(session, m, 6, days_ago=40)
    assert iv.next_question(session) is None


@pytest.mark.parametrize("maturity", [MaturityLevel.CANON.value,
                                      MaturityLevel.VALIDATED.value])
def test_canon_and_validated_are_never_asked_about(session, maturity):
    m = _memory(session, maturity=maturity, confidence_score=0.5)
    _shown(session, m, 8)
    assert iv.next_question(session) is None


def test_authoritative_is_never_asked_about(session):
    m = _memory(session, is_authoritative=True)
    _shown(session, m, 8)
    assert iv.next_question(session) is None


def test_critical_anti_pattern_is_never_asked_about(session):
    m = _memory(session, type=MemoryType.ANTI_PATTERN.value,
                title="Never run migrations from a request handler")
    session.add(AntiPattern(memory_id=m.id, severity=Severity.CRITICAL.value,
                            trigger="request", consequence="outage"))
    session.commit()
    _shown(session, m, 8)
    assert iv.next_question(session) is None


def test_high_anti_pattern_is_a_candidate(session):
    """Only *critical* is Layer 0; a high-severity AP is task-routed like
    any other row and can be genuinely unused."""
    m = _memory(session, type=MemoryType.ANTI_PATTERN.value,
                title="Avoid string concatenation for SQL statements")
    session.add(AntiPattern(memory_id=m.id, severity=Severity.HIGH.value,
                            trigger="sql", consequence="injection"))
    session.commit()
    _shown(session, m, 6)
    assert _forget_q(session)["memory"]["id"] == m.id


def test_another_brains_memory_is_never_asked_about(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    foreign = _memory(session, brain_id="home",
                      title="A private rule nobody in the work brain may see")
    _shown(session, foreign, 8)
    monkeypatch.setenv("MEMEE_BRAIN", "work")
    assert iv.next_question(session) is None


def test_deprecated_and_staged_are_not_candidates(session):
    dep = _memory(session, maturity=MaturityLevel.DEPRECATED.value,
                  title="An already deprecated pattern nobody uses")
    _shown(session, dep, 8)
    staged = _memory(session, status="staged",
                     title="A staged pattern still in the pen")
    _shown(session, staged, 8)
    assert iv.next_question(session) is None


def test_ranked_by_shown_count_then_oldest(session):
    old = datetime.now(timezone.utc) - timedelta(days=100)
    a = _memory(session, title="Shown five times and fairly new")
    b = _memory(session, title="Shown seven times, the worst offender")
    c = _memory(session, title="Shown five times but much older", created_at=old)
    _shown(session, a, 5)
    _shown(session, b, 7)
    _shown(session, c, 5)
    assert _forget_q(session)["memory"]["id"] == b.id
    # Next day, b is answered: the tie between a and c goes to the older c.
    iv.answer(session, f"forget:{b.id}", "keep")
    hidden = iv.suppressed_keys(session)
    cand = iv._forget_candidate(session, hidden)
    assert cand["memory_ref"] == c.id


# ── Answers ───────────────────────────────────────────────────────────────


def test_forget_deprecates_softly_with_an_audit_row(session):
    from memee.engine.router import smart_briefing

    m = _memory(session, title="Retry uploads with jittered backoff always")
    _shown(session, m, 6)
    before = float(m.confidence_score)
    assert m.title in smart_briefing(session, task="fix the flaky uploads "
                                                   "retry backoff",
                                     use_vectors=False)

    q = _forget_q(session)
    result = iv.answer(session, q["key"], "forget")
    assert result["status"] == "forgotten"
    assert result["memory_id"] == m.id

    session.refresh(m)
    assert m.maturity == MaturityLevel.DEPRECATED.value   # row kept
    assert m.deprecated_reason == iv.FORGET_REASON
    assert float(m.confidence_score) == before             # untouched
    assert session.query(AuditEvent).filter_by(
        memory_id=m.id, action=ACTION_DEPRECATE).count() == 1
    assert m.title not in smart_briefing(session, task="fix the flaky uploads "
                                                       "retry backoff",
                                         use_vectors=False)
    assert session.query(InterviewQuestion).one().status == iv.STATUS_ANSWERED


@pytest.mark.parametrize("word", ["yes", "y", "ano", "Forget!"])
def test_forget_synonyms_deprecate(session, word):
    m = _memory(session)
    _shown(session, m, 6)
    q = _forget_q(session)
    assert iv.answer(session, q["key"], word)["status"] == "forgotten"
    session.refresh(m)
    assert m.maturity == MaturityLevel.DEPRECATED.value


def test_keep_changes_nothing_but_silences_the_question(session):
    m = _memory(session)
    _shown(session, m, 6)
    before = (float(m.confidence_score), m.maturity, m.validation_count,
              m.application_count, m.last_validated_at)

    q = _forget_q(session)
    result = iv.answer(session, q["key"], "keep")
    assert result["status"] == "kept"

    session.refresh(m)
    assert (float(m.confidence_score), m.maturity, m.validation_count,
            m.application_count, m.last_validated_at) == before
    assert m.maturity != MaturityLevel.DEPRECATED.value
    assert session.query(AuditEvent).filter_by(memory_id=m.id).count() == 0

    row = session.query(InterviewQuestion).one()
    assert row.status == iv.STATUS_ANSWERED
    assert row.until is not None                          # the kept marker
    assert f"forget:{m.id}" in iv.suppressed_keys(session)
    assert iv.state_report(session)["kept"][0]["key"] == f"forget:{m.id}"


@pytest.mark.parametrize("word", ["no", "n", "ne"])
def test_keep_synonyms(session, word):
    m = _memory(session)
    _shown(session, m, 6)
    q = _forget_q(session)
    assert iv.answer(session, q["key"], word)["status"] == "kept"
    session.refresh(m)
    assert m.maturity != MaturityLevel.DEPRECATED.value


def test_kept_memory_is_not_asked_again_for_ninety_days(session, monkeypatch):
    m = _memory(session)
    _shown(session, m, 6)
    q = _forget_q(session)
    iv.answer(session, q["key"], "keep")
    real_now = datetime.now().astimezone()

    def _at(days):
        monkeypatch.setattr(iv, "_now", lambda: real_now + timedelta(days=days))
        # It is still being shown, still unused, in the new window.
        _shown(session, m, 6, days_ago=1,
               now=(real_now + timedelta(days=days)).astimezone(timezone.utc))
        return iv.next_question(session)

    assert _at(30) is None
    assert _at(89) is None
    again = _at(iv.FORGET_KEEP_DAYS + 1)
    assert again is not None and again["key"] == f"forget:{m.id}"
    # Same row reused, not a duplicate.
    assert session.query(InterviewQuestion).count() == 1


@pytest.mark.parametrize("stray", ["x", "?", "f", "k", "maybe", "delete"])
def test_a_stray_answer_changes_nothing(session, stray):
    m = _memory(session)
    _shown(session, m, 6)
    q = _forget_q(session)
    result = iv.answer(session, q["key"], stray)
    assert result["status"] == "ambiguous"
    assert result["options"] == ["forget", "keep", "later"]
    session.refresh(m)
    assert m.maturity != MaturityLevel.DEPRECATED.value
    assert session.query(InterviewQuestion).one().status == iv.STATUS_ASKED


def test_later_snoozes(session):
    m = _memory(session)
    _shown(session, m, 6)
    q = _forget_q(session)
    result = iv.answer(session, q["key"], "later")
    assert result["status"] == "snoozed"
    assert session.query(InterviewQuestion).one().status == iv.STATUS_SNOOZED
    session.refresh(m)
    assert m.maturity != MaturityLevel.DEPRECATED.value


def test_forget_refuses_a_memory_from_another_brain(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    foreign = _memory(session, brain_id="home",
                      title="The private brain's own unused pattern")
    monkeypatch.setenv("MEMEE_BRAIN", "work")
    row = InterviewQuestion(
        key=f"forget:{foreign.id}", question="Forget?", kind=iv.KIND_FORGET,
        memory_ref=foreign.id, status=iv.STATUS_ASKED, brain_id="work",
        asked_at=datetime.now(timezone.utc),
    )
    session.add(row)
    session.commit()
    assert iv.answer(session, row.key, "forget")["status"] == "unavailable"
    session.refresh(foreign)
    assert foreign.maturity != MaturityLevel.DEPRECATED.value


# ── Priority ──────────────────────────────────────────────────────────────


def _contradiction(session):
    from memee.storage.models import MemoryConnection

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


def _theme(session, tag="android", n=3):
    for i in range(n):
        session.add(Memory(
            type=MemoryType.LESSON.value, title=f"Android note {i} here",
            content="did some work on the android build pipeline", tags=[tag],
        ))
    session.commit()


def test_contradiction_still_wins_over_forget(session):
    m = _memory(session)
    _shown(session, m, 8)
    _contradiction(session)
    assert iv.next_question(session)["kind"] == iv.KIND_CONTRADICTION


def test_forget_wins_over_theme(session):
    _theme(session)
    m = _memory(session)
    _shown(session, m, 6)
    assert iv.next_question(session)["kind"] == iv.KIND_FORGET


def test_forget_wins_over_still_true(session):
    old = datetime.now(timezone.utc) - timedelta(days=200)
    _memory(session, title="Postgres connections are pooled per worker",
            confidence_score=0.92, maturity=MaturityLevel.CANON.value,
            created_at=old)
    m = _memory(session)
    _shown(session, m, 6)
    assert iv.next_question(session)["kind"] == iv.KIND_FORGET


# ── The app-facing shape + dispatcher ─────────────────────────────────────


_SHAPE = {"id", "key", "kind", "text", "hint", "memory", "options"}


def test_open_question_shape_for_every_kind(session):
    # forget
    m = _memory(session)
    _shown(session, m, 6)
    q = iv.next_question(session)
    assert _SHAPE <= set(q)
    assert iv.open_question(session)["id"] == q["id"]
    assert iv.open_question(session)["memory"] == {"id": m.id, "title": m.title}
    iv.skip(session, q["key"])
    # still_true (re-read from the row, not from the candidate)
    old = datetime.now(timezone.utc) - timedelta(days=200)
    st = _memory(session, title="Postgres connections are pooled per worker",
                 confidence_score=0.92, maturity=MaturityLevel.CANON.value,
                 created_at=old)
    row = InterviewQuestion(key=f"still_true:{st.id}", question="Still true?",
                            kind=iv.KIND_STILL_TRUE, memory_ref=st.id,
                            status=iv.STATUS_ASKED,
                            asked_at=datetime.now(timezone.utc))
    session.add(row)
    session.commit()
    o = iv.open_question(session)
    assert _SHAPE <= set(o)
    assert o["options"] == ["yes", "no"] and o["memory"]["id"] == st.id
    assert "yes / no" in o["hint"]
    iv.skip(session, row.key)
    # contradiction — options are the two titles, memory is the first side
    _contradiction(session)
    ids = sorted(x.id for x in session.query(Memory).filter(
        Memory.tags.isnot(None)).all() if "net" in (x.tags or []))
    row = InterviewQuestion(key=f"contradiction:{ids[0]}:{ids[1]}",
                            question="Which holds?", kind=iv.KIND_CONTRADICTION,
                            memory_ref=ids[0], status=iv.STATUS_ASKED,
                            asked_at=datetime.now(timezone.utc))
    session.add(row)
    session.commit()
    o = iv.open_question(session)
    assert _SHAPE <= set(o)
    assert sorted(o["options"]) == sorted(["Always use a timeout",
                                           "Never use a timeout here"])
    assert o["memory"]["id"] == ids[0]
    iv.skip(session, row.key)
    # theme — free text: no memory, no options
    row = InterviewQuestion(key="theme:android", question="Decided?",
                            kind=iv.KIND_THEME, status=iv.STATUS_ASKED,
                            asked_at=datetime.now(timezone.utc))
    session.add(row)
    session.commit()
    o = iv.open_question(session)
    assert _SHAPE <= set(o)
    assert o["memory"] is None and o["options"] == [] and o["hint"]


def test_answer_question_dispatcher_for_forget_by_id(session):
    m = _memory(session)
    _shown(session, m, 6)
    q = iv.next_question(session)
    result = iv.answer_question(session, q["id"], "forget")
    assert result["status"] == "forgotten"
    assert result["id"] == q["id"] and result["key"] == q["key"]
    session.refresh(m)
    assert m.maturity == MaturityLevel.DEPRECATED.value


def test_answer_question_dispatcher_for_still_true_by_key(session):
    old = datetime.now(timezone.utc) - timedelta(days=200)
    st = _memory(session, title="Postgres connections are pooled per worker",
                 confidence_score=0.92, maturity=MaturityLevel.CANON.value,
                 created_at=old)
    q = iv.next_question(session)
    assert q["kind"] == iv.KIND_STILL_TRUE
    before = float(st.confidence_score)
    result = iv.answer_question(session, q["key"], "yes")
    assert result["status"] == "confirmed" and result["id"] == q["id"]
    session.refresh(st)
    assert float(st.confidence_score) >= before


def test_answer_question_dispatcher_dismissals(session):
    m = _memory(session)
    _shown(session, m, 6)
    q = iv.next_question(session)
    assert iv.answer_question(session, q["id"], "")["status"] == "snoozed"
    assert session.query(InterviewQuestion).one().status == iv.STATUS_SNOOZED
    # reopen and skip
    session.query(InterviewQuestion).one().status = iv.STATUS_ASKED
    session.commit()
    assert iv.answer_question(session, q["id"], "skip")["status"] == "skipped"
    assert iv.answer_question(session, "no-such-id", "forget")["status"] == "unknown"
    session.refresh(m)
    assert m.maturity != MaturityLevel.DEPRECATED.value


def test_answer_question_ignores_another_brains_row_id(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    m = _memory(session)
    _shown(session, m, 6)
    q = iv.next_question(session)          # default brain
    monkeypatch.setenv("MEMEE_BRAIN", "work")
    assert iv.answer_question(session, q["id"], "forget")["status"] == "unknown"
    session.refresh(m)
    assert m.maturity != MaturityLevel.DEPRECATED.value


# ── CLI ───────────────────────────────────────────────────────────────────


@pytest.fixture
def cli_session(tmp_path, monkeypatch):
    from memee import config

    db_path = tmp_path / "interview_forget_cli.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "settings", config.Settings(db_path=db_path))

    from memee.storage.database import get_session, init_db

    s = get_session(init_db())
    yield s
    s.close()


def test_cli_shows_the_hint_and_forgets(cli_session):
    from click.testing import CliRunner

    from memee.cli import cli

    m = _memory(cli_session)
    _shown(cli_session, m, 6)
    r = CliRunner().invoke(cli, ["interview"], input="\n")   # bare Enter = later
    assert r.exit_code == 0, r.output
    assert "Forget it?" in r.output
    assert "`forget`" in r.output and "`keep`" in r.output
    assert "Later" in r.output

    cli_session.query(InterviewQuestion).one().status = iv.STATUS_ASKED
    cli_session.commit()
    r = CliRunner().invoke(cli, ["interview", "--answer", "forget"])
    assert r.exit_code == 0, r.output
    assert "Forgotten" in r.output
    cli_session.expire_all()
    assert cli_session.get(Memory, m.id).maturity == MaturityLevel.DEPRECATED.value


def test_cli_keep_and_list(cli_session):
    from click.testing import CliRunner

    from memee.cli import cli

    m = _memory(cli_session)
    _shown(cli_session, m, 6)
    r = CliRunner().invoke(cli, ["interview", "--answer", "keep"])
    assert r.exit_code == 0, r.output
    assert "Kept" in r.output
    r = CliRunner().invoke(cli, ["interview", "--list"])
    assert r.exit_code == 0, r.output
    assert "Kept until" in r.output and f"forget:{m.id}" in r.output
    cli_session.expire_all()
    assert cli_session.get(Memory, m.id).maturity != MaturityLevel.DEPRECATED.value
