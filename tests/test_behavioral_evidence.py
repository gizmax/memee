"""Behavioural evidence — fractional, fenced movement of the Beta posterior.

``engine/behavioral.py`` is the second evidence channel next to the
usage-only implicit credit: a memory *used* in a corroborated session earns a
fractional α; a memory shown/applied in a session that ended in a fix commit
or a user correction (or that lost a flagged conflict) earns a fractional β.

The guards each have a test here, including the regression for the 2026-09-02
audit hole (a 5-validated / 4-invalidated memory resurrected by implicit
credit): a contested memory takes no behavioural support at all.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from memee.engine import behavioral
from memee.engine.citations import short_hash
from memee.engine.confidence import evaluate_maturity
from memee.engine.outcome import learn_from_outcome
from memee.engine.telemetry import record_briefing_event
from memee.storage.audit import (
    ACTION_INVALIDATE_BEHAVIORAL,
    ACTION_SESSION_CORROBORATED,
    ACTION_VALIDATE,
    ACTION_VALIDATE_BEHAVIORAL,
)
from memee.storage.models import (
    AuditEvent,
    BehavioralEvidence,
    MaturityLevel,
    Memory,
    MemoryConnection,
    MemoryType,
)

T0 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)


def day(n: int) -> datetime:
    return T0 + timedelta(days=n)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MEMEE_TELEMETRY", "1")
    monkeypatch.setenv("MEMEE_USAGE_LEARNING", "1")
    monkeypatch.setenv("MEMEE_OUTCOME_LEARNING", "1")
    monkeypatch.setenv("MEMEE_BEHAVIORAL_EVIDENCE", "1")


def _mem(session, title="Retry uploads with exponential backoff", **kw) -> Memory:
    m = Memory(
        type=kw.pop("type", MemoryType.PATTERN.value),
        title=title,
        content=f"{title} - body long enough to be real content for the gate.",
        tags=kw.pop("tags", ["uploads", "retry"]),
        confidence_score=kw.pop("confidence_score", 0.5),
        maturity=kw.pop("maturity", MaturityLevel.HYPOTHESIS.value),
        application_count=kw.pop("application_count", 1),  # usage credit came first
        **kw,
    )
    session.add(m)
    session.commit()
    return m


def _support(session, m, *, d=0, project="", sess=None, **kw) -> float:
    w = behavioral.record_support(
        session, m, project_key_=project,
        session_key=sess if sess is not None else f"s-{d}-{project}",
        now=day(d), **kw,
    )
    session.commit()
    return w


def _ledger(session, m, polarity=None):
    q = session.query(BehavioralEvidence).filter_by(memory_id=m.id)
    if polarity:
        q = q.filter_by(polarity=polarity)
    return q.all()


def _actions(session, m) -> list[str]:
    return [
        a for (a,) in session.query(AuditEvent.action)
        .filter(AuditEvent.memory_id == m.id).all()
    ]


# ── positive evidence ────────────────────────────────────────────────────


def test_support_is_fractional_audited_and_never_an_explicit_validation(session):
    m = _mem(session)
    w = _support(session, m)
    assert w == pytest.approx(0.3)
    session.refresh(m)
    assert m.alpha == pytest.approx(1.3)
    assert m.beta == 1.0
    assert m.confidence_score == pytest.approx(1.3 / 2.3)
    # the explicit gates and markers are untouched
    assert (m.validation_count or 0) == 0
    assert (m.project_count or 0) == 0
    assert m.last_validated_at is None
    acts = _actions(session, m)
    assert ACTION_VALIDATE_BEHAVIORAL in acts
    assert ACTION_VALIDATE not in acts            # distinct from explicit validate


def test_once_per_memory_per_project_per_day(session):
    m = _mem(session)
    assert _support(session, m, project="p1", sess="a") > 0
    assert _support(session, m, project="p1", sess="b") == 0     # same project, same day
    assert _support(session, m, project="p2", sess="c") > 0      # other project is fine
    assert _support(session, m, project="p1", d=1, sess="d") > 0  # next day is fine
    assert len(_ledger(session, m)) == 3


def test_new_project_gets_cross_project_bonus_and_repeats_diminish(session):
    m = _mem(session)
    first = _support(session, m, project="p1", d=0)
    second_project = _support(session, m, project="p2", d=1)
    repeat = _support(session, m, project="p1", d=2)
    assert first == pytest.approx(0.3 * 1.5)
    assert second_project == pytest.approx(0.3 * 1.5)
    assert repeat == pytest.approx(0.3 * 0.95)       # same project: diminishing, no bonus


def test_new_model_family_gets_cross_model_bonus_once(session):
    m = _mem(session, source_model="gpt-5")
    a = _support(session, m, project="p1", d=0, model_name="claude-opus-4")
    b = _support(session, m, project="p1", d=1, model_name="claude-sonnet-4")
    assert a == pytest.approx(0.3 * 1.5 * 1.3)
    assert b == pytest.approx(0.3 * 0.95)            # family already seen


def test_daily_weight_cap_per_memory(session):
    m = _mem(session)
    got = [_support(session, m, project=f"p{i}", d=0) for i in range(5)]
    assert sum(got) == pytest.approx(behavioral.DEFAULT_DAILY_CAP)
    assert got[-1] == 0.0


def test_implicit_total_is_capped_relative_to_explicit_evidence(session):
    m = _mem(session)
    for i in range(40):
        _support(session, m, project=f"p{i}", d=i)
    session.refresh(m)
    total = sum(r.weight for r in _ledger(session, m, "support"))
    assert total <= behavioral.IMPLICIT_BASE_CAP + 1e-9
    assert m.alpha == pytest.approx(1.0 + total)

    # explicit evidence raises the ceiling, proportionally
    m2 = _mem(session, title="Cache DNS lookups in the resolver", tags=["dns"])
    m2.alpha = 5.0                                    # 4.0 explicit
    session.commit()
    for i in range(80):
        _support(session, m2, project=f"q{i}", d=i)
    total2 = sum(r.weight for r in _ledger(session, m2, "support"))
    assert total2 <= behavioral.IMPLICIT_BASE_CAP + 0.5 * 4.0 + 1e-9
    assert total2 > behavioral.IMPLICIT_BASE_CAP


def test_kill_switch(session, monkeypatch):
    monkeypatch.setenv("MEMEE_BEHAVIORAL_EVIDENCE", "0")
    m = _mem(session)
    assert _support(session, m) == 0.0
    assert _ledger(session, m) == []
    session.refresh(m)
    assert (m.alpha, m.beta) == (1.0, 1.0)


def test_deprecated_and_staged_memories_get_nothing(session):
    dead = _mem(session, title="Old retired advice about retries")
    dead.deprecated_at = day(0)
    staged = _mem(session, title="Draft idea still in the pen", status="staged")
    session.commit()
    assert _support(session, dead) == 0.0
    assert _support(session, staged) == 0.0


# ── promotion: breadth, ceiling, canon ───────────────────────────────────


def test_validated_needs_three_distinct_projects(session):
    m = _mem(session)
    _support(session, m, project="p1", d=0)
    _support(session, m, project="p2", d=1)
    _support(session, m, project="p3", d=2)
    session.refresh(m)
    # 0.45 * 3 = 1.35 -> alpha 2.35, c = 0.70
    assert m.confidence_score >= 0.7
    assert m.maturity == MaturityLevel.VALIDATED.value
    assert (m.project_count or 0) == 0                # the explicit gate untouched

    n = _mem(session, title="Prefer idempotency keys on every POST", tags=["http"])
    _support(session, n, project="p1", d=0)
    _support(session, n, project="p2", d=1)
    session.refresh(n)
    assert n.maturity == MaturityLevel.TESTED.value   # two projects: not enough


def test_validated_by_sessions_needs_distinct_days_and_sessions(session):
    m = _mem(session)
    for i in range(4):
        _support(session, m, project="solo", d=i)
    session.refresh(m)
    assert m.maturity == MaturityLevel.TESTED.value
    _support(session, m, project="solo", d=4)
    session.refresh(m)
    assert m.confidence_score >= 0.7
    assert m.maturity == MaturityLevel.VALIDATED.value


def test_same_session_on_many_days_is_not_session_breadth(session):
    m = _mem(session)
    for i in range(8):
        _support(session, m, project="solo", d=i, sess="one-forever")
    session.refresh(m)
    assert m.confidence_score >= 0.7
    assert m.maturity == MaturityLevel.TESTED.value   # one session, however long


def test_llm_source_quarantine_not_lifted_by_session_breadth(session):
    m = _mem(session, source_type="llm")
    for i in range(6):
        _support(session, m, project="solo", d=i)
    session.refresh(m)
    assert m.maturity == MaturityLevel.TESTED.value
    # two distinct projects lift it, as everywhere else
    n = _mem(session, title="LLM drafted note about queue draining", source_type="llm")
    for i, p in enumerate(["a", "b", "c"]):
        _support(session, n, project=p, d=i)
    session.refresh(n)
    assert n.maturity == MaturityLevel.VALIDATED.value


def test_behaviour_alone_never_reaches_canon(session):
    m = _mem(session)
    # every other canon precondition present, evidence purely behavioural
    m.project_count = 5
    session.commit()
    for i in range(60):
        _support(session, m, project=f"p{i}", d=i)
    session.refresh(m)
    assert m.maturity != MaturityLevel.CANON.value
    assert m.maturity == MaturityLevel.VALIDATED.value
    assert evaluate_maturity(m) != MaturityLevel.CANON.value


def test_canon_gate_ignores_the_behavioural_share_of_alpha(session):
    # explicit alpha-evidence 4.0 (LLR 2.12 < 2.94) + 2.0 behavioural would
    # cross the SPRT upper boundary (3.18) - but canon must not count it.
    m = _mem(session)
    m.project_count = 5
    m.validation_count = 4
    m.alpha = 5.0
    m.confidence_score = 5.0 / 6.0
    session.commit()
    for i in range(10):
        _support(session, m, project=f"p{i}", d=i)
    session.refresh(m)
    assert m.alpha > 6.9                               # the behavioural α did land
    assert m.maturity != MaturityLevel.CANON.value
    assert evaluate_maturity(m) != MaturityLevel.CANON.value

    # whereas the same memory with enough EXPLICIT evidence is canon
    k = _mem(session, title="Explicitly validated rule about timeouts", tags=["net"])
    k.project_count = 5
    k.validation_count = 8
    k.alpha = 8.0
    k.confidence_score = 8.0 / 9.0
    session.commit()
    assert evaluate_maturity(k) == MaturityLevel.CANON.value


# ── the audit hole ───────────────────────────────────────────────────────


def test_contested_memory_cannot_be_resurrected_by_usage(session):
    """2026-09-02: 5 validations + 4 invalidations, demoted to tested, then
    climbed back on implicit credits. Behavioural support must not land."""
    m = _mem(session, maturity=MaturityLevel.TESTED.value)
    m.alpha, m.beta = 6.0, 5.0
    m.validation_count, m.invalidation_count = 5, 4
    m.project_count = 4
    m.confidence_score = 6.0 / 11.0
    session.commit()

    for i in range(30):
        assert _support(session, m, project=f"p{i % 6}", d=i) == 0.0
    session.refresh(m)
    assert (m.alpha, m.beta) == (6.0, 5.0)
    assert m.maturity == MaturityLevel.TESTED.value
    assert _ledger(session, m) == []
    assert behavioral.validated_breadth(m) == (False, 0)


def test_contested_memory_via_the_stop_hook_path(session):
    from memee.engine.feedback import post_task_review

    m = _mem(session, maturity=MaturityLevel.TESTED.value)
    m.alpha, m.beta = 6.0, 5.0
    m.validation_count, m.invalidation_count = 5, 4
    m.confidence_score = 6.0 / 11.0
    session.commit()
    for i in range(11):
        sid = f"hole-{i}"
        record_briefing_event(session, "t", 1, shown_memory_ids=[m.id], session_id=sid)
        post_task_review(
            session, diff_text="+++ b/x.py\n+print(1)\n", outcome="success",
            commit_message="chore: ship it", session_id=sid,
        )
    session.expire_all()
    got = session.get(Memory, m.id)
    assert (got.alpha, got.beta) == (6.0, 5.0)
    assert got.maturity == MaturityLevel.TESTED.value


def test_uncontested_memory_with_a_stale_invalidation_still_blocked_until_dominated(session):
    m = _mem(session)
    m.alpha, m.beta = 4.0, 2.0                         # 3.0 vs 1.0 explicit
    m.invalidation_count = 1
    session.commit()
    assert behavioral.is_contested(m) is False         # 3.0 >= 3 * 1.0
    m.beta = 2.5                                       # 3.0 < 3 * 1.5
    assert behavioral.is_contested(m) is True


# ── negative evidence ────────────────────────────────────────────────────


def _brief(session, m, sid):
    record_briefing_event(session, "upload task", 1, shown_memory_ids=[m.id], session_id=sid)


def test_fix_commit_in_the_same_area_is_soft_invalidation(session):
    m = _mem(session)
    _brief(session, m, "fx-1")
    out = behavioral.record_fix_commit_contra(
        session, session_id="fx-1", project_path="",
        commit_message="fix: retry backoff was broken for large payloads",
        diff_text="+++ b/app/uploads/retry.py\n",
    )
    assert out["contra"] == 1
    session.refresh(m)
    assert m.beta == pytest.approx(1.3)
    assert m.alpha == 1.0
    assert (m.invalidation_count or 0) == 0           # not a hard invalidation
    assert ACTION_INVALIDATE_BEHAVIORAL in _actions(session, m)
    assert m.maturity != MaturityLevel.DEPRECATED.value


def test_fix_commit_elsewhere_or_non_fix_commit_is_not_contrary(session):
    m = _mem(session)
    _brief(session, m, "fx-2")
    unrelated = behavioral.record_fix_commit_contra(
        session, session_id="fx-2", project_path="",
        commit_message="fix: typo in the readme", diff_text="+++ b/README.md\n",
    )
    plain = behavioral.record_fix_commit_contra(
        session, session_id="fx-2", project_path="",
        commit_message="feat: retry backoff for uploads", diff_text="+++ b/app/uploads/retry.py\n",
    )
    other_session = behavioral.record_fix_commit_contra(
        session, session_id="someone-else", project_path="",
        commit_message="fix: retry backoff uploads", diff_text="",
    )
    assert unrelated["contra"] == plain["contra"] == other_session["contra"] == 0
    assert _ledger(session, m) == []


def test_post_task_review_wires_fix_commit_contra(session):
    from memee.engine.feedback import post_task_review

    m = _mem(session)
    _brief(session, m, "fx-3")
    post_task_review(
        session, diff_text="+++ b/app/uploads/retry.py\n+x = 1\n",
        outcome="success", commit_message="revert: retry backoff change for uploads",
        session_id="fx-3",
    )
    session.expire_all()
    got = session.get(Memory, m.id)
    assert got.beta == pytest.approx(1.3)
    assert got.alpha == 1.0                            # a fix commit corroborates nothing


def test_contra_is_capped_and_never_retires_a_memory(session):
    m = _mem(session)
    m.application_count = 5                            # touch_events >= 3
    session.commit()
    for i in range(60):
        behavioral.record_contra(
            session, m, source=behavioral.SOURCE_CORRECTION,
            project_key_=f"p{i}", session_key=f"s{i}", now=day(i),
        )
        session.commit()
    session.refresh(m)
    total = sum(r.weight for r in _ledger(session, m, "contra"))
    assert total <= behavioral.CONTRA_CAP + 1e-9
    assert m.maturity != MaturityLevel.DEPRECATED.value
    assert m.deprecated_at is None


def test_contra_can_demote_validated_but_not_canon(session):
    m = _mem(session)
    for i, p in enumerate(["a", "b", "c"]):
        _support(session, m, project=p, d=i)
    session.refresh(m)
    assert m.maturity == MaturityLevel.VALIDATED.value
    for i in range(4):
        behavioral.record_contra(
            session, m, source=behavioral.SOURCE_CORRECTION,
            project_key_=f"x{i}", session_key=f"cs{i}", now=day(10 + i),
        )
    session.commit()
    session.refresh(m)
    assert m.maturity == MaturityLevel.TESTED.value    # falsification is possible

    c = _mem(session, title="Canon rule that users sometimes dispute", tags=["net"],
             maturity=MaturityLevel.CANON.value)
    c.alpha, c.beta = 12.0, 1.0
    c.project_count, c.validation_count = 5, 11
    session.commit()
    behavioral.record_contra(session, c, source=behavioral.SOURCE_CORRECTION,
                             project_key_="z", session_key="zz", now=day(1))
    session.commit()
    session.refresh(c)
    assert c.beta > 1.0                                # evidence recorded
    assert c.maturity == MaturityLevel.CANON.value     # the lifecycle re-judges canon


# ── user correction (transcript) ─────────────────────────────────────────


def _line(role, content):
    return json.dumps({"type": role, "message": {"role": role, "content": content}})


def _text(role, text):
    return _line(role, [{"type": "text", "text": text}])


def _transcript(tmp_path, lines):
    p = tmp_path / "t.jsonl"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(p)


def test_correction_right_after_applying_a_memory_is_contra(session, tmp_path):
    from memee.engine.transcript import credit_correction_contra, parse_transcript

    m = _mem(session)
    h = short_hash(m.id)
    path = _transcript(tmp_path, [
        _text("user", "please add the uploader"),
        _text("assistant", f"Applying exponential backoff here [mem:{h}] for the retries."),
        _text("user", "no, that's wrong - the server already retries"),
    ])
    out = credit_correction_contra(session, path, parse_transcript(path), session_id="c-1")
    assert out["contra"] == 1
    session.refresh(m)
    assert m.beta == pytest.approx(1.5)                # correction weight 0.5
    assert (m.invalidation_count or 0) == 0


def test_correction_not_adjacent_to_the_memory_or_not_a_correction_is_ignored(session, tmp_path):
    from memee.engine.transcript import credit_correction_contra, parse_transcript

    m = _mem(session)
    h = short_hash(m.id)
    path = _transcript(tmp_path, [
        _text("user", "add the uploader"),
        _text("assistant", f"Applying backoff [mem:{h}]."),
        _text("user", "great, now add tests"),                     # not a correction
        _text("assistant", "Adding tests."),
        _text("user", "no, that's wrong - use pytest"),            # corrects the tests turn
    ])
    out = credit_correction_contra(session, path, parse_transcript(path), session_id="c-2")
    assert out["contra"] == 0
    assert _ledger(session, m) == []


# ── conflict losers ──────────────────────────────────────────────────────


def _conflict(session):
    winner = _mem(session, title="Always use a timeout on outbound HTTP calls",
                  tags=["http"], maturity=MaturityLevel.VALIDATED.value,
                  confidence_score=0.8)
    loser = _mem(session, title="Never use a timeout on outbound HTTP calls",
                 tags=["http"], confidence_score=0.5)
    loser.has_conflict = True
    session.add(MemoryConnection(
        source_id=loser.id, target_id=winner.id,
        relationship_type="contradicts", strength=0.9,
    ))
    session.commit()
    return winner, loser


def test_conflict_loser_gets_weight_once_per_pair(session):
    winner, loser = _conflict(session)
    out = behavioral.record_conflict_losses(session)
    assert out["losers"] == 1
    session.refresh(loser)
    session.refresh(winner)
    assert loser.beta == pytest.approx(1.4)
    assert (winner.alpha, winner.beta) == (1.0, 1.0)
    again = behavioral.record_conflict_losses(session)
    assert again["losers"] == 0
    session.refresh(loser)
    assert loser.beta == pytest.approx(1.4)


def test_flagged_pair_with_no_winner_is_left_alone(session):
    a = _mem(session, title="Prefer tabs for indentation in Makefiles", tags=["make"])
    b = _mem(session, title="Prefer spaces for indentation in Makefiles", tags=["make"])
    a.has_conflict = b.has_conflict = True
    session.add(MemoryConnection(source_id=a.id, target_id=b.id,
                                 relationship_type="contradicts", strength=0.9))
    session.commit()
    assert behavioral.record_conflict_losses(session)["losers"] == 0


# ── wiring: outcome + transcript ─────────────────────────────────────────


def _learn(session, m, sid, **kw):
    record_briefing_event(session, "task", 1, shown_memory_ids=[m.id], session_id=sid)
    kw.setdefault("success", True)
    return learn_from_outcome(session, session_id=sid, project_path="", **kw)


def test_outcome_needs_strong_corroboration_for_behavioural_support(session):
    m = _mem(session)
    r = _learn(session, m, "o-1", patterns_followed=1)         # keyword match only
    assert r["learned"] == 1 and r["behavioral"] == 0
    session.refresh(m)
    assert m.alpha == 1.0

    n = _mem(session, title="Batch inserts inside one transaction", tags=["db"])
    r = _learn(session, n, "o-2", commit_landed=True, commit_message="feat: batch inserts")
    assert r["behavioral"] == 1
    session.refresh(n)
    assert n.alpha == pytest.approx(1.3)
    assert session.query(AuditEvent).filter_by(
        action=ACTION_SESSION_CORROBORATED, actor_session="o-2").count() == 1

    f = _mem(session, title="Lock files before concurrent writes", tags=["io"])
    r = _learn(session, f, "o-3", commit_landed=True, commit_message="fix: lock files")
    assert r["reason"] == "not-success" or r["behavioral"] == 0
    session.refresh(f)
    assert f.alpha == 1.0

    t = _mem(session, title="Run migrations before the app boots", tags=["ops"])
    r = _learn(session, t, "o-4", tests_passed=True)
    assert r["behavioral"] == 1


def test_outcome_kill_switch_keeps_usage_credit(session, monkeypatch):
    monkeypatch.setenv("MEMEE_BEHAVIORAL_EVIDENCE", "0")
    m = _mem(session)
    r = _learn(session, m, "k-1", commit_landed=True, commit_message="feat: x")
    assert r["learned"] == 1 and r["behavioral"] == 0
    session.refresh(m)
    assert m.alpha == 1.0 and m.application_count == 2


def test_tool_grounded_usage_needs_a_corroborated_session(session, tmp_path):
    from memee.engine.transcript import credit_tool_grounded_usage, parse_transcript

    m = _mem(session, title="Retry uploads with exponential backoff and jitter")

    def tx(name):
        return _transcript(tmp_path, [
            _line("assistant", [{"type": "tool_use", "id": "t1",
                                 "name": "mcp__memee__memory_get", "input": {}}]),
            _line("user", [{"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "text", "text": json.dumps(
                    {"memory": {"id": m.id, "title": m.title}})}]}]),
            _text("assistant", f"Using [mem:{short_hash(m.id)}] for the upload retries."),
        ])

    path = tx("a")
    turns = parse_transcript(path)
    credit_tool_grounded_usage(session, path, turns, session_id="tg-1")
    session.refresh(m)
    assert m.application_count == 2 and m.alpha == 1.0        # usage only

    behavioral.mark_session_corroborated(session, "tg-2")
    session.commit()
    credit_tool_grounded_usage(session, path, turns, session_id="tg-2")
    session.refresh(m)
    assert m.alpha == pytest.approx(1.3)
    assert _ledger(session, m)[0].source == behavioral.SOURCE_TOOL_GROUNDED


def test_dream_cycle_runs_the_conflict_pass(session):
    from memee.engine.dream import run_dream_cycle

    winner, loser = _conflict(session)
    stats = run_dream_cycle(session)
    session.commit()
    session.refresh(loser)
    assert stats.get("conflict_losers") == 1
    assert loser.beta == pytest.approx(1.4)


# ── project identity ─────────────────────────────────────────────────────


def test_project_key_treats_scratch_as_no_project_and_collapses_repo_subdirs(
    session, tmp_path, monkeypatch
):
    # a temp directory is not a project: it cannot manufacture breadth
    assert behavioral.project_key(session, str(tmp_path)) == ""
    assert behavioral.project_key(session, "") == ""
    assert behavioral.project_key(session, "my-app") == "my-app"   # a label

    monkeypatch.setattr(behavioral, "_SCRATCH_ROOTS", ("/nonexistent-scratch",))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "pkg" / "deep").mkdir(parents=True)
    root = str(repo.resolve())
    assert behavioral.project_key(session, str(repo / "pkg" / "deep")) == root
    assert behavioral.project_key(session, root) == root

    from memee.storage.models import Organization, Project

    org = Organization(name="o")
    session.add(org)
    session.flush()
    proj = Project(organization_id=org.id, name="repo", path=root)
    session.add(proj)
    session.commit()
    assert behavioral.project_key(session, str(repo / "pkg")) == proj.id


def test_correction_by_vocabulary_overlap_when_the_turn_cites_nothing(session, tmp_path):
    from memee.engine.transcript import credit_correction_contra, parse_transcript

    m = _mem(session)                                   # title/tags: uploads retry backoff exponential
    _brief(session, m, "ov-1")
    path = _transcript(tmp_path, [
        _text("user", "make the uploads reliable"),
        _text("assistant", "I added retry with exponential backoff to the uploads."),
        _text("user", "no, that's wrong - the server already retries"),
        _text("assistant", "Understood."),
        _text("user", "no, that's wrong, tabs not spaces"),   # corrects an unrelated turn
    ])
    out = credit_correction_contra(session, path, parse_transcript(path), session_id="ov-1")
    assert out["contra"] == 1
    session.refresh(m)
    assert m.beta == pytest.approx(1.5)

    other = _mem(session, title="Prefer idempotency keys on every POST", tags=["http"])
    _brief(session, other, "ov-2")
    path2 = _transcript(tmp_path, [
        _text("user", "make the uploads reliable"),
        _text("assistant", "I added retry with exponential backoff to the uploads."),
        _text("user", "no, that's wrong - the server already retries"),
    ])
    out2 = credit_correction_contra(session, path2, parse_transcript(path2), session_id="ov-2")
    assert out2["contra"] == 0                           # shown memory is about something else
