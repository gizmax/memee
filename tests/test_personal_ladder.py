"""Personal-edition maturity ladder — breadth in time and independent sessions.

``engine/personal_ladder.py`` adds a second way up the ladder for a
single-user brain. Each condition has a test, and so does each way it must
NOT promote: a burst, one long session, contradiction, contest, conflict, the
LLM quarantine when its lift is off, the Pro edition — and canon on
model-judged evidence alone.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from memee import config
from memee.config import Settings
from memee.engine import behavioral
from memee.engine.confidence import evaluate_maturity, update_confidence
from memee.storage.audit import ACTION_INVALIDATE, log_event
from memee.storage.models import (
    BehavioralEvidence,
    InterviewQuestion,
    MaturityLevel,
    Memory,
    MemoryType,
    MemoryValidation,
    Project,
    ProjectMemory,
)

T0 = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
V = MaturityLevel.VALIDATED.value
T = MaturityLevel.TESTED.value
CANON = MaturityLevel.CANON.value


def day(n: int) -> datetime:
    return T0 + timedelta(days=n)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MEMEE_EDITION", "personal")
    monkeypatch.setenv("MEMEE_BEHAVIORAL_EVIDENCE", "1")


def _mem(session, title="Re-read the file before retrying a failed edit", **kw):
    m = Memory(
        type=kw.pop("type", MemoryType.LESSON.value),
        title=title,
        content=f"{title}: the replacement must match the file as it stands now.",
        tags=kw.pop("tags", ["editing", "tools"]),
        maturity=kw.pop("maturity", T),
        application_count=kw.pop("application_count", 1),
        source_type=kw.pop("source_type", "llm"),
        **kw,
    )
    session.add(m)
    session.commit()
    return m


def _sessions(session, m, days, *, projects=("solo",), sess_prefix="s"):
    for i, d in enumerate(days):
        behavioral.record_support(
            session, m, project_key_=projects[i % len(projects)],
            session_key=f"{sess_prefix}-{i}", now=day(d),
        )
    session.commit()
    session.refresh(m)


def _human_validate(session, m, d, *, model=None, human=True):
    session.add(MemoryValidation(
        memory_id=m.id, validated=True, validator_model=model,
        context={"human": True} if human else {}, created_at=day(d),
    ))
    update_confidence(m, validated=True)
    session.commit()
    session.refresh(m)


WEEKS = [0, 4, 8, 12, 16]          # 5 sessions, 5 days, 16-day span


# ── validated ─────────────────────────────────────────────────────────────


def test_llm_memory_reaches_validated_on_sessions_over_weeks(session):
    m = _mem(session)
    _sessions(session, m, WEEKS)
    assert evaluate_maturity(m) == V


def test_org_ladder_alone_would_not_promote_it(session, monkeypatch):
    """The same evidence under Pro: single project, LLM-sourced, below 0.7."""
    m = _mem(session)
    _sessions(session, m, WEEKS)
    monkeypatch.setenv("MEMEE_EDITION", "pro")
    assert evaluate_maturity(m) == T


def test_a_burst_is_not_established(session):
    m = _mem(session)
    _sessions(session, m, [0, 1, 2, 3, 4])      # span 4 days
    assert evaluate_maturity(m) == T


def test_too_few_sessions(session):
    m = _mem(session)
    _sessions(session, m, [0, 8, 16, 24])       # 4 sessions over 24 days
    assert evaluate_maturity(m) == T


def test_one_long_session_is_one_session(session):
    m = _mem(session)
    for d in WEEKS:
        behavioral.record_support(
            session, m, project_key_="solo", session_key="forever", now=day(d)
        )
    session.commit()
    assert evaluate_maturity(m) == T


def test_confidence_floor(session, monkeypatch):
    m = _mem(session)
    _sessions(session, m, WEEKS)
    monkeypatch.setattr(config.settings, "personal_validated_min_confidence", 0.95)
    assert evaluate_maturity(m) == T


def test_contra_evidence_blocks(session):
    m = _mem(session)
    _sessions(session, m, WEEKS)
    behavioral.record_contra(
        session, m, source=behavioral.SOURCE_FIX_COMMIT,
        project_key_="solo", session_key="fix", now=day(17),
    )
    session.commit()
    assert evaluate_maturity(m) == T


def test_hard_invalidation_blocks(session):
    m = _mem(session)
    _sessions(session, m, WEEKS)
    session.add(MemoryValidation(memory_id=m.id, validated=False, created_at=day(5)))
    update_confidence(m, validated=False)
    session.commit()
    assert evaluate_maturity(m) != V


def test_interview_no_blocks(session):
    """A soft "no" leaves no counter behind, only the audit row."""
    m = _mem(session)
    _sessions(session, m, WEEKS)
    log_event(session, ACTION_INVALIDATE, m)
    session.commit()
    assert evaluate_maturity(m) == T


def test_conflict_flag_blocks(session):
    m = _mem(session)
    _sessions(session, m, WEEKS)
    m.has_conflict = True
    session.commit()
    assert evaluate_maturity(m) == T


def test_llm_quarantine_kept_when_lift_is_off(session, monkeypatch):
    monkeypatch.setattr(
        config.settings, "personal_validated_lifts_llm_quarantine", False
    )
    m = _mem(session)
    _sessions(session, m, WEEKS)
    assert evaluate_maturity(m) == T
    n = _mem(session, title="Prefer a dry run before any bulk operation")
    _sessions(session, n, WEEKS, projects=("a", "b"))
    assert evaluate_maturity(n) == V           # two projects lift it


def test_sessions_past_the_implicit_cap_still_count_for_breadth(session):
    """Once the lifetime α cap binds, later uses are booked at weight 0: the
    posterior stops moving, the breadth keeps growing."""
    m = _mem(session)
    days = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 20]
    _sessions(session, m, days)
    rows = session.query(BehavioralEvidence).filter_by(memory_id=m.id).all()
    assert len(rows) == len(days)
    assert any(r.weight == 0 for r in rows)
    assert sum(r.weight for r in rows) <= behavioral.IMPLICIT_BASE_CAP + 1e-9
    assert evaluate_maturity(m) == V            # span 20 only via the late row


def test_weight_zero_rows_do_not_widen_the_org_breadth_rule(session, monkeypatch):
    m = _mem(session, source_type="human")
    _sessions(session, m, list(range(12)), sess_prefix="x")
    zero = [r for r in session.query(BehavioralEvidence).filter_by(memory_id=m.id)
            if r.weight == 0]
    assert zero
    b = behavioral._breadth(m)
    assert len(b.sessions) == 12 - len(zero)


def test_project_scoped_memory_is_validated_for_its_project(session, org):
    p = Project(organization_id=org.id, name="ShelfApp", path="/repos/shelfapp")
    session.add(p)
    session.commit()
    m = _mem(session, title="ShelfApp keeps reserved ids out of the removed set")
    session.add(ProjectMemory(project_id=p.id, memory_id=m.id))
    session.commit()
    _sessions(session, m, WEEKS, projects=(p.id,))
    assert evaluate_maturity(m) == V
    from memee.engine.scope import SCOPE_PROJECT, memory_scope, registered_project_names

    assert memory_scope(m, registered_project_names(session)) == SCOPE_PROJECT


# ── canon ─────────────────────────────────────────────────────────────────

CANON_DAYS = [0, 6, 12, 18, 24, 30, 36]        # 7 sessions over 36 days


def test_model_judged_evidence_alone_never_reaches_canon(session):
    m = _mem(session)
    _sessions(session, m, CANON_DAYS, projects=("a", "b"))
    for d in (37, 38):
        session.add(MemoryValidation(
            memory_id=m.id, validated=True, validator_model="claude-opus",
            created_at=day(d),
        ))
        update_confidence(m, validated=True, model_name="claude-opus")
    session.commit()
    assert evaluate_maturity(m) == V


def test_canon_with_two_human_confirmations(session):
    m = _mem(session)
    _sessions(session, m, CANON_DAYS, projects=("a", "b"))
    _human_validate(session, m, 37)
    assert evaluate_maturity(m) == V            # one is not enough
    _human_validate(session, m, 40)
    assert evaluate_maturity(m) == CANON


def test_interview_answers_count_as_human_confirmations(session):
    m = _mem(session)
    _sessions(session, m, CANON_DAYS, projects=("a", "b"))
    for d in (37, 41):
        session.add(InterviewQuestion(
            key=f"still_true:{m.id}:{d}", question="still true?",
            kind="still_true", memory_ref=m.id, status="answered",
            answered_at=day(d), answered_memory_id=m.id,
        ))
    session.commit()
    assert evaluate_maturity(m) == CANON


def test_human_confirmations_on_one_day_count_once(session):
    m = _mem(session)
    _sessions(session, m, CANON_DAYS, projects=("a", "b"))
    _human_validate(session, m, 37)
    _human_validate(session, m, 37)
    assert evaluate_maturity(m) == V


def test_canon_needs_two_projects(session):
    m = _mem(session)
    _sessions(session, m, CANON_DAYS, projects=("solo",))
    _human_validate(session, m, 37)
    _human_validate(session, m, 40)
    assert evaluate_maturity(m) == V


def test_canon_needs_the_span(session):
    m = _mem(session)
    _sessions(session, m, [0, 3, 6, 9, 12, 15, 18], projects=("a", "b"))
    _human_validate(session, m, 19)
    _human_validate(session, m, 20)
    assert evaluate_maturity(m) == V            # 20 days < 30


def test_canon_needs_the_sprt_session_count(session, monkeypatch):
    """The configured floor can never go below the SPRT failure-free bound."""
    monkeypatch.setattr(config.settings, "personal_canon_min_sessions", 1)
    m = _mem(session)
    _sessions(session, m, [0, 15, 30], projects=("a", "b"))
    _human_validate(session, m, 31)
    _human_validate(session, m, 35)
    assert evaluate_maturity(m) == V            # 3 + 2 explicit = 5 < 6
    from memee.engine.personal_ladder import _min_canon_sessions

    assert _min_canon_sessions() == 6


def test_project_scoped_memory_never_canon(session, org):
    session.add(Project(organization_id=org.id, name="ShelfApp", path="/repos/s"))
    session.commit()
    m = _mem(session, title="ShelfApp keeps reserved ids out of the removed set")
    _sessions(session, m, CANON_DAYS, projects=("a", "b"))
    _human_validate(session, m, 37)
    _human_validate(session, m, 40)
    assert evaluate_maturity(m) == V


def test_canon_falls_on_contradiction(session):
    m = _mem(session)
    _sessions(session, m, CANON_DAYS, projects=("a", "b"))
    _human_validate(session, m, 37)
    _human_validate(session, m, 40)
    assert evaluate_maturity(m) == CANON
    behavioral.record_contra(
        session, m, source=behavioral.SOURCE_CORRECTION,
        project_key_="a", session_key="oops", now=day(45),
    )
    session.commit()
    assert evaluate_maturity(m) != CANON


def test_contested_memory_never_climbs(session):
    m = _mem(session, source_type="human")
    m.invalidation_count = 1
    m.beta = 3.0
    session.commit()
    _sessions(session, m, CANON_DAYS, projects=("a", "b"))
    assert evaluate_maturity(m) not in (V, CANON)


def test_pro_never_uses_the_personal_rungs(session, monkeypatch):
    m = _mem(session)
    _sessions(session, m, CANON_DAYS, projects=("a", "b"))
    _human_validate(session, m, 37)
    _human_validate(session, m, 40)
    assert evaluate_maturity(m) == CANON
    monkeypatch.setenv("MEMEE_EDITION", "pro")
    # The org ladder's own behavioural-breadth path still gives validated;
    # canon needs project_count >= 5 and explicit SPRT evidence there.
    assert evaluate_maturity(m) == V


# ── configuration ─────────────────────────────────────────────────────────


def test_org_thresholds_did_not_move():
    s = Settings()
    assert (s.tested_min_applications, s.validated_min_confidence,
            s.validated_min_projects) == (1, 0.7, 3)
    assert (s.canon_min_confidence, s.canon_min_projects,
            s.canon_min_validations) == (0.85, 5, 10)
    assert (s.deprecated_max_confidence, s.deprecated_min_applications) == (0.2, 3)
    assert (behavioral.MIN_PROJECTS, behavioral.MIN_SESSION_DAYS,
            behavioral.IMPLICIT_BASE_CAP) == (3, 5, 2.0)


def test_pro_edition_defaults_did_not_move():
    from memee.edition import edition_defaults

    pro = edition_defaults("pro")
    assert pro["allowed_realms"] == ["professional", "project"]
    assert pro["promotion"] == {"team": True, "org": True}
    assert "maturity" not in pro


def test_personal_thresholds_are_env_tunable(monkeypatch):
    monkeypatch.setenv("MEMEE_PERSONAL_VALIDATED_MIN_SESSIONS", "9")
    monkeypatch.setenv("MEMEE_PERSONAL_VALIDATED_MIN_SPAN_DAYS", "30")
    monkeypatch.setenv("MEMEE_PERSONAL_CANON_MIN_HUMAN_CONFIRMATIONS", "3")
    monkeypatch.setenv("MEMEE_PERSONAL_VALIDATED_LIFTS_LLM_QUARANTINE", "0")
    s = Settings()
    assert s.personal_validated_min_sessions == 9
    assert s.personal_validated_min_span_days == 30
    assert s.personal_canon_min_human_confirmations == 3
    assert s.personal_validated_lifts_llm_quarantine is False


def test_cli_validate_marks_the_row_human(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from memee.cli import cli
    from memee.storage.database import get_session, init_db

    db_path = tmp_path / "cli.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "settings", Settings(db_path=db_path))
    runner = CliRunner()
    runner.invoke(cli, ["init"])
    rec = runner.invoke(cli, [
        "record", "lesson", "Re-read the file before retrying a failed edit",
        "-c", "The replacement must match the file exactly as it stands now.",
        "-t", "editing,tools",
    ])
    assert rec.exit_code == 0, rec.output
    s = get_session(init_db())
    mid = s.query(Memory).one().id
    s.close()
    assert runner.invoke(cli, ["validate", mid[:8]]).exit_code == 0
    s = get_session(init_db())
    v = s.query(MemoryValidation).filter_by(memory_id=mid).one()
    assert v.context == {"human": True}
    s.close()
