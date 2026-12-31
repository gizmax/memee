"""LLM-judged usage: the drain worker asks which shown memories a finished
session used or contradicted, and books only verdicts it can verify.

Never calls a real LLM: ``session_llm.call_llm`` is monkeypatched with a fake
that answers the extraction prompt and the judge prompt separately.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from click.testing import CliRunner

from memee.engine import behavioral, session_llm, usage_judge
from memee.engine.citations import short_hash
from memee.engine.layer_stats import layer_usage, usage_totals
from memee.engine.llm_extract import LLMError
from memee.engine.telemetry import record_briefing_event
from memee.storage.audit import (
    ACTION_SESSION_JUDGED,
    ACTION_USAGE_JUDGED,
    USAGE_CREDIT_ACTIONS,
)
from memee.storage.models import (
    AntiPattern,
    AuditEvent,
    BehavioralEvidence,
    MaturityLevel,
    Memory,
    MemoryType,
    Organization,
    Project,
    ProjectMemory,
    SessionLearnQueue,
    utcnow,
)

SID = "sess-judge-1"
PROJ = "/proj/judge-app"
APPLIED = "I added a ten second timeout to every outbound API call so the uploader never hangs."


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name, val in (
        ("MEMEE_TELEMETRY", "1"), ("MEMEE_USAGE_LEARNING", "1"),
        ("MEMEE_OUTCOME_LEARNING", "1"), ("MEMEE_BEHAVIORAL_EVIDENCE", "1"),
    ):
        monkeypatch.setenv(name, val)
    for name in (
        "MEMEE_AGENT", "MEMEE_SESSION_ID", "CLAUDE_SESSION_ID",
        usage_judge.ENABLED_ENV, usage_judge.UNCORROBORATED_ENV,
        session_llm.MAX_ITEMS_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def _line(role, text, **extra):
    payload = {"type": role, "message": {"role": role, "content": text}}
    payload.update(extra)
    return json.dumps(payload)


def _transcript(tmp_path, assistant_text=APPLIED, user_after="Thanks, that works.",
                name="s.jsonl", sid=SID):
    path = tmp_path / name
    path.write_text("\n".join([
        _line("user", "Make the uploader robust against slow outbound API calls.",
              sessionId=sid),
        _line("assistant", [{"type": "text", "text": assistant_text}]),
        _line("user", user_after),
        _line("assistant", [{"type": "text", "text": "Done; the change is in place."}]),
    ]) + "\n", encoding="utf-8")
    return str(path)


def _mem(session, title, tags=("http", "timeout", "outbound"), **kw):
    m = Memory(
        type=kw.pop("type", MemoryType.PATTERN.value),
        title=title,
        content=f"{title}. Without it a stalled upstream hangs the worker forever.",
        tags=list(tags),
        confidence_score=0.5,
        maturity=MaturityLevel.HYPOTHESIS.value,
        source_agent=kw.pop("source_agent", "import:chatgpt"),
        source_session=kw.pop("source_session", "decompose:abc"),
        **kw,
    )
    session.add(m)
    session.commit()
    return m


def _brief(session, mems, sid=SID):
    text = "\n".join(
        f"  ✓ [mem:{short_hash(m.id)} · hypothesis 50%] {m.title}" for m in mems
    )
    eid = record_briefing_event(
        session, "make the uploader robust", len(mems),
        shown_memory_ids=[m.id for m in mems], briefing_text=text, session_id=sid,
    )
    assert eid is not None
    session.expire_all()
    return eid


def _project(session, path=PROJ):
    org = session.query(Organization).first()
    p = Project(organization_id=org.id, name=path.rsplit("/", 1)[-1], path=path)
    session.add(p)
    session.commit()
    return p


def _enqueue(session, path, sid=SID):
    session_llm.enqueue_session(
        session, session_id=sid, transcript_path=path, cwd=PROJ, project=PROJ,
    )


class FakeLLM:
    """Answers the extraction prompt and the judge prompt separately."""

    def __init__(self, verdicts=None, items=None, judge_raises=False):
        self.verdicts = verdicts or []
        self.items = items or []
        self.judge_raises = judge_raises
        self.calls: list[list[dict]] = []

    def __call__(self, messages, **kw):
        self.calls.append(messages)
        if messages[0]["content"].startswith("You audit ONE"):
            if self.judge_raises:
                raise LLMError("Server disconnected")
            return json.dumps({"verdicts": self.verdicts})
        return json.dumps({"items": self.items})

    @property
    def judge_calls(self):
        return [c for c in self.calls if c[0]["content"].startswith("You audit ONE")]


def _used(mem, quote="added a ten second timeout to every outbound API call"):
    return {"id": short_hash(mem.id), "verdict": "used", "quote": quote}


def _actions(session, mid=None, action=None):
    q = session.query(AuditEvent)
    if mid:
        q = q.filter(AuditEvent.memory_id == mid)
    if action:
        q = q.filter(AuditEvent.action == action)
    return q.all()


# ── what was shown ────────────────────────────────────────────────────────


def test_shown_memories_are_the_sessions_bullets_only(session):
    a = _mem(session, "Use a timeout on every outbound API call")
    b = _mem(session, "Retry idempotent uploads with jittered backoff")
    _brief(session, [a])
    _brief(session, [b], sid="another-session")
    shown = usage_judge.shown_memories(session, SID)
    assert [s.id for s in shown] == [a.id]
    assert shown[0].short == short_hash(a.id)
    assert shown[0].via.startswith("briefing:")
    assert usage_judge.shown_memories(session, "") == []


def test_shown_memories_skip_staged_and_critical_anti_patterns(session):
    staged = _mem(session, "Staged lesson about outbound API timeouts", status="staged")
    crit = _mem(session, "Never ship without a timeout on outbound calls",
                type=MemoryType.ANTI_PATTERN.value)
    session.add(AntiPattern(memory_id=crit.id, severity="critical",
                            trigger="t", consequence="c"))
    session.commit()
    _brief(session, [staged, crit])
    assert usage_judge.shown_memories(session, SID) == []


# ── trust but verify ──────────────────────────────────────────────────────


def _shown(session, mem):
    return [usage_judge.ShownMemory(
        id=mem.id, short=short_hash(mem.id), title=mem.title,
        excerpt=mem.content, tags=tuple(mem.tags),
    )]


DIGEST = "Assistant: " + APPLIED


def test_verdict_with_a_verbatim_quote_is_accepted(session):
    m = _mem(session, "Use a timeout on every outbound API call")
    reply = json.dumps({"verdicts": [_used(m, "  added a ten   second timeout TO every outbound API call ")]})
    res = usage_judge.parse_verdicts(reply, _shown(session, m), DIGEST)
    assert [v["id"] for v in res.accepted] == [m.id]
    assert res.dropped == {}


def test_quote_not_in_transcript_is_dropped(session):
    m = _mem(session, "Use a timeout on every outbound API call")
    # Quoting the memory's own text proves nothing: it is not in the session.
    reply = json.dumps({"verdicts": [_used(m, "a stalled upstream hangs the worker forever")]})
    res = usage_judge.parse_verdicts(reply, _shown(session, m), DIGEST)
    assert res.accepted == []
    assert res.dropped == {"quote_not_found": 1}


def test_memory_not_shown_is_dropped(session):
    m = _mem(session, "Use a timeout on every outbound API call")
    other = _mem(session, "Some memory this session never saw at all")
    reply = json.dumps({"verdicts": [_used(other)]})
    res = usage_judge.parse_verdicts(reply, _shown(session, m), DIGEST)
    assert res.accepted == [] and res.dropped == {"not_shown": 1}


def test_short_quote_conflicting_and_ignored_verdicts(session):
    m = _mem(session, "Use a timeout on every outbound API call")
    sh = short_hash(m.id)
    res = usage_judge.parse_verdicts(json.dumps({"verdicts": [
        {"id": sh, "verdict": "used", "quote": "timeout"},
    ]}), _shown(session, m), DIGEST)
    assert res.accepted == [] and res.dropped == {"quote_too_short": 1}

    res = usage_judge.parse_verdicts(json.dumps({"verdicts": [
        _used(m),
        {"id": sh, "verdict": "contradicted", "quote": "so the uploader never hangs"},
    ]}), _shown(session, m), DIGEST)
    assert res.accepted == [] and res.dropped == {"conflicting": 1}

    res = usage_judge.parse_verdicts(json.dumps({"verdicts": [
        {"id": sh, "verdict": "ignored"}, {"id": sh, "verdict": "maybe?"},
    ]}), _shown(session, m), DIGEST)
    assert res.accepted == [] and res.ignored == 2 and res.dropped == {}


def test_malformed_json_is_no_verdicts_not_an_error(session):
    m = _mem(session, "Use a timeout on every outbound API call")
    for reply in ("not json at all", '{"verdicts": "nope"}', "", "[1, 2]"):
        res = usage_judge.parse_verdicts(reply, _shown(session, m), DIGEST)
        assert res.accepted == []


# ── the drain, end to end ─────────────────────────────────────────────────


def test_drain_books_a_judged_use(session, tmp_path, monkeypatch):
    _project(session)
    m = _mem(session, "Use a timeout on every outbound API call")
    _brief(session, [m])
    _enqueue(session, _transcript(tmp_path))
    fake = FakeLLM(verdicts=[_used(m)])
    monkeypatch.setattr(session_llm, "call_llm", fake)

    report = session_llm.drain(session, limit=5)

    assert len(fake.judge_calls) == 1
    assert report["verdicts_used"] == 1 and report["judged_sessions"] == 1
    session.expire_all()
    rows = _actions(session, m.id, ACTION_USAGE_JUDGED)
    assert len(rows) == 1
    # Signed by the worker, never by the memory's own (import) provenance.
    assert rows[0].actor_agent == usage_judge.JUDGE_ACTOR
    assert rows[0].actor_session == SID
    mem = session.get(Memory, m.id)
    assert mem.application_count == 1
    assert mem.maturity == MaturityLevel.TESTED.value
    ev = session.query(BehavioralEvidence).filter_by(memory_id=m.id).one()
    assert ev.source == behavioral.SOURCE_JUDGED_USE
    # Uncorroborated session: half the support weight (0.3 × 0.5, ×1.5 for a
    # project the memory had never been supported in).
    assert ev.weight == pytest.approx(0.3 * 0.5 * 1.5)
    assert len(_actions(session, action=ACTION_SESSION_JUDGED)) == 1
    assert session.query(SessionLearnQueue).one().status == session_llm.STATUS_DONE


def test_corroborated_session_earns_full_weight(session, tmp_path, monkeypatch):
    _project(session)
    m = _mem(session, "Use a timeout on every outbound API call")
    _brief(session, [m])
    behavioral.mark_session_corroborated(session, SID)
    session.commit()
    _enqueue(session, _transcript(tmp_path))
    monkeypatch.setattr(session_llm, "call_llm", FakeLLM(verdicts=[_used(m)]))
    session_llm.drain(session, limit=5)
    ev = session.query(BehavioralEvidence).filter_by(memory_id=m.id).one()
    assert ev.weight == pytest.approx(0.3 * 1.5)


def test_uncorroborated_factor_zero_requires_corroboration(session, tmp_path, monkeypatch):
    monkeypatch.setenv(usage_judge.UNCORROBORATED_ENV, "0")
    m = _mem(session, "Use a timeout on every outbound API call")
    _brief(session, [m])
    _enqueue(session, _transcript(tmp_path))
    monkeypatch.setattr(session_llm, "call_llm", FakeLLM(verdicts=[_used(m)]))
    session_llm.drain(session, limit=5)
    assert session.query(BehavioralEvidence).count() == 0
    assert len(_actions(session, m.id, ACTION_USAGE_JUDGED)) == 1  # use is still on record


def test_no_memories_shown_means_no_judge_call(session, tmp_path, monkeypatch):
    _enqueue(session, _transcript(tmp_path))
    fake = FakeLLM()
    monkeypatch.setattr(session_llm, "call_llm", fake)
    report = session_llm.drain(session, limit=5)
    assert len(fake.calls) == 1 and fake.judge_calls == []
    assert "judged_sessions" not in report
    assert _actions(session, action=ACTION_SESSION_JUDGED) == []


def test_kill_switch_disables_the_judge(session, tmp_path, monkeypatch):
    monkeypatch.setenv(usage_judge.ENABLED_ENV, "0")
    m = _mem(session, "Use a timeout on every outbound API call")
    _brief(session, [m])
    _enqueue(session, _transcript(tmp_path))
    fake = FakeLLM(verdicts=[_used(m)])
    monkeypatch.setattr(session_llm, "call_llm", fake)
    session_llm.drain(session, limit=5)
    assert fake.judge_calls == []
    assert _actions(session, m.id, ACTION_USAGE_JUDGED) == []


def test_rejected_verdicts_book_nothing(session, tmp_path, monkeypatch):
    m = _mem(session, "Use a timeout on every outbound API call")
    unseen = _mem(session, "A memory from another conversation entirely")
    _brief(session, [m])
    _enqueue(session, _transcript(tmp_path))
    monkeypatch.setattr(session_llm, "call_llm", FakeLLM(verdicts=[
        _used(m, "this sentence was never said in the session"),
        _used(unseen),
    ]))
    report = session_llm.drain(session, limit=5)
    assert report["verdicts_dropped"] == 2
    assert report["verdicts_dropped_by"] == {"quote_not_found": 1, "not_shown": 1}
    assert _actions(session, action=ACTION_USAGE_JUDGED) == []
    assert session.query(BehavioralEvidence).count() == 0
    # The session was still judged (nothing to book is an answer).
    assert len(_actions(session, action=ACTION_SESSION_JUDGED)) == 1


def test_judge_failure_retries_the_whole_job_and_applies_nothing(session, tmp_path, monkeypatch):
    m = _mem(session, "Use a timeout on every outbound API call")
    _brief(session, [m])
    _enqueue(session, _transcript(tmp_path))
    lesson = [{"type": "decision", "title": "Outbound calls get a ten second timeout",
               "content": "Chosen because a stalled upstream hung the uploader; applies to every outbound call.",
               "scope": "project", "tags": ["http"]}]
    monkeypatch.setattr(session_llm, "call_llm",
                        FakeLLM(verdicts=[_used(m)], items=lesson, judge_raises=True))
    report = session_llm.drain(session, limit=5)
    assert report["retried"] == 1
    row = session.query(SessionLearnQueue).one()
    assert row.status == session_llm.STATUS_PENDING
    assert session.query(Memory).filter(Memory.status == "staged").count() == 0
    assert _actions(session, action=ACTION_USAGE_JUDGED) == []


def test_redraining_a_session_never_credits_twice(session, tmp_path, monkeypatch):
    _project(session)
    m = _mem(session, "Use a timeout on every outbound API call")
    _brief(session, [m])
    _enqueue(session, _transcript(tmp_path))
    monkeypatch.setattr(session_llm, "call_llm", FakeLLM(verdicts=[_used(m)]))
    session_llm.drain(session, limit=5)

    row = session.query(SessionLearnQueue).one()
    row.status = session_llm.STATUS_PENDING
    session.commit()
    fake = FakeLLM(verdicts=[_used(m)])
    monkeypatch.setattr(session_llm, "call_llm", fake)
    session_llm.drain(session, limit=5)

    assert fake.judge_calls == []          # already judged: nothing asked
    assert len(_actions(session, m.id, ACTION_USAGE_JUDGED)) == 1
    assert session.query(BehavioralEvidence).count() == 1
    assert session.get(Memory, m.id).application_count == 1

    # apply_verdicts on its own is idempotent too.
    res = usage_judge.JudgeResult(accepted=[{
        "id": m.id, "short": short_hash(m.id), "title": m.title,
        "verdict": "used", "quote": "x" * 20,
    }])
    assert usage_judge.apply_verdicts(session, res, session_id=SID)["skipped"] == "already_judged"


def test_existing_session_credit_is_not_doubled(session, tmp_path, monkeypatch):
    """The Stop hook already credited the memory in this session: the judge
    records the proven use, but application_count moves only once."""
    from memee.engine.outcome import learn_from_outcome

    m = _mem(session, "Use a timeout on every outbound API call")
    _brief(session, [m])
    learn_from_outcome(session, session_id=SID, success=True, patterns_followed=1)
    session.expire_all()
    assert session.get(Memory, m.id).application_count == 1
    _enqueue(session, _transcript(tmp_path))
    monkeypatch.setattr(session_llm, "call_llm", FakeLLM(verdicts=[_used(m)]))
    session_llm.drain(session, limit=5)
    session.expire_all()
    assert session.get(Memory, m.id).application_count == 1
    assert len(_actions(session, m.id, ACTION_USAGE_JUDGED)) == 1
    assert ACTION_USAGE_JUDGED in USAGE_CREDIT_ACTIONS


def test_contradicted_goes_through_the_capped_contra_path(session, tmp_path, monkeypatch):
    m = _mem(session, "Use a timeout on every outbound API call")
    _brief(session, [m])
    _enqueue(session, _transcript(
        tmp_path, user_after="No, that timeout broke the large uploads, remove it."))
    monkeypatch.setattr(session_llm, "call_llm", FakeLLM(verdicts=[{
        "id": short_hash(m.id), "verdict": "contradicted",
        "quote": "No, that timeout broke the large uploads",
    }]))
    report = session_llm.drain(session, limit=5)
    assert report["verdicts_contradicted"] == 1
    ev = session.query(BehavioralEvidence).filter_by(memory_id=m.id).one()
    assert ev.polarity == behavioral.POLARITY_CONTRA
    assert ev.source == behavioral.SOURCE_JUDGED_CONTRA
    assert _actions(session, m.id, ACTION_USAGE_JUDGED) == []
    assert session.get(Memory, m.id).application_count in (0, None)


# ── the behavioural guards hold for the judged source ─────────────────────


def _judge(session, mem, sid, verdict="used", project=PROJ, now=None):
    res = usage_judge.JudgeResult(accepted=[{
        "id": mem.id, "short": short_hash(mem.id), "title": mem.title,
        "verdict": verdict, "quote": "q" * 20,
    }])
    r = usage_judge.apply_verdicts(session, res, session_id=sid, project=project, now=now)
    session.commit()
    return r


def test_once_per_memory_per_project_per_day(session):
    m = _mem(session, "Use a timeout on every outbound API call")
    now = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
    _judge(session, m, "s1", now=now)
    _judge(session, m, "s2", now=now + timedelta(hours=1))
    assert session.query(BehavioralEvidence).count() == 1


def test_contested_memory_gets_no_judged_support(session):
    m = _mem(session, "Use a timeout on every outbound API call",
             invalidation_count=1, beta=2.0)
    assert behavioral.is_contested(m)
    _judge(session, m, "s1")
    assert session.query(BehavioralEvidence).count() == 0


def test_judged_support_is_capped_and_never_above_validated(session):
    m = _mem(session, "Use a timeout on every outbound API call")
    start = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
    for day in range(40):
        _judge(session, m, f"s{day}", project=f"/proj/p{day % 7}",
               now=start + timedelta(days=day))
    session.expire_all()
    mem = session.get(Memory, m.id)
    total = behavioral.implicit_total(mem, behavioral.POLARITY_SUPPORT)
    assert total <= behavioral.IMPLICIT_BASE_CAP + 1e-9
    assert mem.maturity != MaturityLevel.CANON.value


def test_judged_contra_is_capped_and_cannot_deprecate(session):
    m = _mem(session, "Use a timeout on every outbound API call")
    start = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
    for day in range(30):
        _judge(session, m, f"c{day}", verdict="contradicted",
               project=f"/proj/p{day}", now=start + timedelta(days=day))
    session.expire_all()
    mem = session.get(Memory, m.id)
    assert behavioral.implicit_total(mem, behavioral.POLARITY_CONTRA) <= behavioral.CONTRA_CAP + 1e-9
    assert mem.maturity != MaturityLevel.DEPRECATED.value
    assert mem.deprecated_at is None


# ── adoption / layer stats ────────────────────────────────────────────────


def test_judged_use_counts_as_proven(session, tmp_path, monkeypatch):
    m = _mem(session, "Use a timeout on every outbound API call")
    _brief(session, [m])
    _enqueue(session, _transcript(tmp_path))
    monkeypatch.setattr(session_llm, "call_llm", FakeLLM(verdicts=[_used(m)]))
    session_llm.drain(session, limit=5)

    cutoff = utcnow() - timedelta(days=1)
    t = usage_totals(session, cutoff)
    assert t["by_kind"]["judged"] == 1 and t["proven"] == 1
    layers = layer_usage(session, cutoff)["layers"]
    assert sum(d["proven"] for d in layers.values()) == 1


def test_cli_adoption_shows_the_judged_column(tmp_path, monkeypatch):
    db_path = tmp_path / "adopt.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config
    from memee.cli import cli
    from memee.storage.audit import log_event
    from memee.storage.database import get_session, init_db

    config.settings = config.Settings(db_path=db_path)
    db = get_session(init_db())
    m = Memory(type="pattern", title="Use a timeout on outbound API calls",
               content="Body long enough to be real content here.", tags=["http"])
    db.add(m)
    db.commit()
    log_event(db, ACTION_USAGE_JUDGED, m, actor_agent=usage_judge.JUDGE_ACTOR,
              actor_session=SID, commit=True)
    db.close()
    out = CliRunner().invoke(cli, ["adoption"])
    assert out.exit_code == 0, out.output
    assert "judged 1" in out.output


# ── dry run, redaction ────────────────────────────────────────────────────


def test_dry_run_prints_verdicts_and_writes_nothing(tmp_path, monkeypatch):
    db_path = tmp_path / "dry.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config
    from memee.cli import cli
    from memee.storage.database import get_session, init_db

    config.settings = config.Settings(db_path=db_path)
    db = get_session(init_db())
    db.add(Organization(name="o"))
    db.commit()
    m = _mem(db, "Use a timeout on every outbound API call")
    _brief(db, [m])
    _enqueue(db, _transcript(tmp_path))
    verdicts, sh = [_used(m)], short_hash(m.id)
    db.close()
    monkeypatch.setattr(session_llm, "call_llm", FakeLLM(verdicts=verdicts))

    out = CliRunner().invoke(cli, ["learn", "--drain", "--dry-run"])
    assert out.exit_code == 0, out.output
    assert f"would record used [mem:{sh}]" in out.output

    db = get_session(init_db())
    assert db.query(AuditEvent).filter(AuditEvent.action.in_(
        [ACTION_USAGE_JUDGED, ACTION_SESSION_JUDGED])).count() == 0
    assert db.query(BehavioralEvidence).count() == 0
    assert db.query(SessionLearnQueue).one().status == session_llm.STATUS_PENDING
    db.close()


def test_secrets_are_redacted_before_either_prompt(session, tmp_path, monkeypatch):
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    m = _mem(session, "Use a timeout on every outbound API call")
    _brief(session, [m])
    _enqueue(session, _transcript(
        tmp_path, assistant_text=f"{APPLIED} Token used: {secret}",
        user_after=f"No, never paste {secret} again."))
    fake = FakeLLM(verdicts=[_used(m)])
    monkeypatch.setattr(session_llm, "call_llm", fake)
    session_llm.drain(session, limit=5)
    assert len(fake.calls) == 2
    for msgs in fake.calls:
        assert all(secret not in msg["content"] for msg in msgs)


# ── intake: cap and scope ─────────────────────────────────────────────────


def test_parse_items_scope_defaults_to_project():
    reply = json.dumps({"items": [
        {"type": "fact", "title": "The team files everything under one shared drive",
         "content": "Matters when looking for prior documents; always search there first.",
         "scope": "general"},
        {"type": "fact", "title": "This matter's deadline is set by the court registry",
         "content": "Applies to this case only; check the registry before planning work."},
        {"type": "lesson", "title": "Weird scope value falls back to project scope",
         "content": "An unrecognised scope stays home, the conservative choice.",
         "scope": "planet"},
    ]})
    scopes = [i["scope"] for i in session_llm.parse_items(reply)]
    assert scopes == ["general", "project", "project"]


_ITEMS = {
    "project": ("Chose weekly filing review for this matter",
                "Chosen over daily review because filings arrive in weekly batches; "
                "applies while the batch cadence holds."),
    "general": ("Client letters always get a second reader before sending",
                "Two typos reached a client last quarter; a second reader catches "
                "them, so it applies to every outgoing letter."),
}


def _item(scope):
    title, content = _ITEMS[scope]
    return {"type": "decision", "title": title, "content": content,
            "tags": ["review"], "scope": scope}


def test_project_scope_links_the_project_and_general_stays_global(session):
    proj = _project(session)
    r1 = session_llm.record_item(session, _item("project"), project=PROJ, session_id=SID)
    r2 = session_llm.record_item(session, _item("general"), project=PROJ, session_id=SID)
    session.commit()
    assert r1["status"] == r2["status"] == "staged"
    p_mem = session.get(Memory, r1["memory_id"])
    g_mem = session.get(Memory, r2["memory_id"])
    assert p_mem.context == {"applies_to": "project", "project": "judge-app",
                             "home_project": proj.id}
    assert g_mem.context == {"applies_to": "general", "project": "judge-app"}
    links = {pm.memory_id for pm in session.query(ProjectMemory).filter_by(project_id=proj.id)}
    assert p_mem.id in links and g_mem.id not in links


def test_record_item_never_registers_a_phantom_project(session):
    r = session_llm.record_item(session, _item("project"), project="/does/not/exist/app")
    session.commit()
    assert r["status"] == "staged"
    assert session.query(Project).count() == 0
    assert session.query(ProjectMemory).count() == 0
