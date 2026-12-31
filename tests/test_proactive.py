"""The proactive loop: dream-time insight + question, SessionStart notice,
weekly profile synthesis into staging, and the fast staging review.

No test calls a real LLM: ``chat_completion`` / ``session_llm.call_llm`` are
the monkeypatch seams, and ``llm_configured`` is forced where an endpoint is
needed.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

import memee.mcp_server as ms
from memee.cli import cli
from memee.engine import insight, interview, profile_synth, proactive, stage_review
from memee.engine.episodes import record_episode
from memee.engine.profile import set_fact
from memee.storage.models import (
    InsightEvent,
    InterviewQuestion,
    MaturityLevel,
    Memory,
    MemoryType,
)
from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED

# 2026-10-25 is a Sunday; 2026-10-21 a Wednesday.
SUNDAY = datetime(2026, 10, 25, 9, 0, tzinfo=timezone.utc)
WEDNESDAY = datetime(2026, 10, 21, 9, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in (
        "MEMEE_QUIET", "MEMEE_INTERVIEW", "MEMEE_DREAM_INSIGHT",
        "MEMEE_DREAM_INTERVIEW", "MEMEE_SESSION_NOTICE", "MEMEE_INSIGHT_DIGEST",
        "MEMEE_INSIGHT_LLM", "MEMEE_PROFILE_SYNTH", "MEMEE_PROFILE_SYNTH_DAY",
        "MEMEE_LLM_BASE_URL", "MEMEE_SESSION_LLM_BASE_URL", "MEMEE_HOME",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def cli_session(tmp_path, monkeypatch):
    """A DB the CLI's / MCP server's own ``init_db()`` will reach (the settings
    singleton is built at import, so MEMEE_DB_PATH alone is not enough)."""
    from memee import config

    db_path = tmp_path / "proactive_cli.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "settings", config.Settings(db_path=db_path))
    monkeypatch.setattr(ms, "_cached_engine", None)
    monkeypatch.setattr(ms, "_cached_factory", None)

    from memee.storage.database import get_session, init_db

    s = get_session(init_db())
    yield s
    s.close()


def _failing(session, title="Use library X for parsing documents"):
    m = Memory(
        type=MemoryType.LESSON.value, title=title, content="it broke repeatedly",
        tags=["parsing"], maturity=MaturityLevel.TESTED.value,
        validation_count=1, invalidation_count=5,
    )
    session.add(m)
    session.commit()
    return m


def _old_confident(session, title="Postgres connections are pooled per worker"):
    m = Memory(
        type=MemoryType.PATTERN.value, title=title,
        content="every worker keeps its own pool of connections",
        tags=["db"], maturity=MaturityLevel.VALIDATED.value,
        confidence_score=0.9,
        created_at=datetime.now(timezone.utc) - timedelta(days=90),
        updated_at=datetime.now(timezone.utc) - timedelta(days=90),
    )
    session.add(m)
    session.commit()
    return m


def _staged(session, title="Prefers short written status updates", **kw):
    m = Memory(
        type="observation", title=title,
        content="Writes status updates in two or three lines, not reports.",
        tags=["style"], status=STATUS_STAGED, quality_score=4.2,
        source_type="llm", source_agent="session-llm", **kw,
    )
    session.add(m)
    session.commit()
    return m


# ── nightly insight pass ──────────────────────────────────────────────────


def test_insight_pass_persists_events_and_writes_digest(session, tmp_path):
    _failing(session)
    stats = proactive.run_insight_pass(session, now=WEDNESDAY)
    assert stats["items"] >= 1
    rows = session.query(InsightEvent).filter(InsightEvent.status == "shown").all()
    assert any(r.key.startswith("failing:") for r in rows)

    digest = Path(stats["digest"])
    assert digest.name == "insight-20261021.md"
    assert digest.parent.name == "briefs"
    text = digest.read_text()
    assert "Use library X" in text and "is failing" in text

    # Idempotent: a second run the same night adds no duplicate rows.
    before = session.query(InsightEvent).count()
    proactive.run_insight_pass(session, now=WEDNESDAY)
    assert session.query(InsightEvent).count() == before


def test_insight_pass_empty_brain_writes_nothing(session):
    stats = proactive.run_insight_pass(session, now=WEDNESDAY)
    assert stats["items"] == 0 and stats["digest"] is None
    assert session.query(InsightEvent).count() == 0


def test_insight_pass_dry_run_and_kill_switches(session, monkeypatch):
    _failing(session)
    dry = proactive.run_insight_pass(session, dry_run=True, now=WEDNESDAY)
    assert dry["items"] >= 1 and "Use library X" in dry["text"]
    assert dry["digest"] is None
    assert session.query(InsightEvent).count() == 0

    monkeypatch.setenv("MEMEE_DREAM_INSIGHT", "0")
    off = proactive.run_insight_pass(session, now=WEDNESDAY)
    assert off["enabled"] is False and off["digest"] is None

    monkeypatch.delenv("MEMEE_DREAM_INSIGHT")
    monkeypatch.setenv("MEMEE_INSIGHT_DIGEST", "0")
    nofile = proactive.run_insight_pass(session, now=WEDNESDAY)
    assert nofile["items"] >= 1 and nofile["digest"] is None
    assert session.query(InsightEvent).count() >= 1


def test_insight_pass_adds_narrative_only_with_an_endpoint(session, monkeypatch):
    _failing(session)
    calls = []

    def fake_chat(messages, **kw):
        calls.append(kw)
        return "Parsing keeps failing; retire library X first."

    monkeypatch.setattr("memee.engine.llm_extract.chat_completion", fake_chat)

    stats = proactive.run_insight_pass(session, now=WEDNESDAY)
    assert stats["narrative"] is False and calls == []   # no endpoint set

    monkeypatch.setenv("MEMEE_LLM_BASE_URL", "http://llm.invalid/v1")
    stats = proactive.run_insight_pass(session, now=WEDNESDAY)
    assert stats["narrative"] is True and len(calls) == 1
    assert "retire library X first" in Path(stats["digest"]).read_text()


def test_insight_pass_survives_a_dead_endpoint(session, monkeypatch):
    _failing(session)
    monkeypatch.setenv("MEMEE_LLM_BASE_URL", "http://llm.invalid/v1")

    def boom(*a, **k):
        raise RuntimeError("Server disconnected")

    monkeypatch.setattr("memee.engine.llm_extract.chat_completion", boom)
    stats = proactive.run_insight_pass(session, now=WEDNESDAY)
    assert stats["items"] >= 1 and stats["narrative"] is False
    assert stats["digest"]


def test_digest_files_are_not_rotated_by_the_brief_archive(tmp_path):
    from memee.bar import briefs

    d = briefs.briefs_dir()
    d.mkdir(parents=True)
    (d / "insight-20260101.md").write_text("old digest")
    for i in range(briefs.BRIEFS_RETAIN + 3):
        (d / f"20260102T0000{i:02d}-brief.md").write_text("b")
    briefs._rotate(d)
    assert (d / "insight-20260101.md").exists()
    assert briefs.latest_brief().name != "insight-20260101.md"


# ── interview in dream ────────────────────────────────────────────────────


def _theme(session, tag="refactor", n=3):
    for i in range(n):
        session.add(Memory(
            type=MemoryType.LESSON.value, title=f"Refactor note {i} here",
            content="did some refactor work on the payment module", tags=[tag],
        ))
    session.commit()


def test_interview_pass_mints_the_days_question_once(session):
    _old_confident(session)
    q = proactive.run_interview_pass(session)
    assert q and q["question"]
    assert session.query(InterviewQuestion).count() == 1
    again = proactive.run_interview_pass(session)
    assert again["key"] == q["key"]
    assert session.query(InterviewQuestion).count() == 1


def test_interview_pass_dry_run_spends_no_slot(session):
    _old_confident(session)
    q = proactive.run_interview_pass(session, dry_run=True)
    assert q
    assert session.query(InterviewQuestion).count() == 0


def test_interview_pass_kill_switches(session, monkeypatch):
    _old_confident(session)
    monkeypatch.setenv("MEMEE_DREAM_INTERVIEW", "0")
    assert proactive.run_interview_pass(session) is None
    monkeypatch.delenv("MEMEE_DREAM_INTERVIEW")
    monkeypatch.setenv("MEMEE_INTERVIEW", "0")
    assert proactive.run_interview_pass(session) is None
    assert session.query(InterviewQuestion).count() == 0


def test_digest_mentions_the_waiting_question(session):
    _failing(session)
    _old_confident(session)
    q = proactive.run_interview_pass(session)
    stats = proactive.run_insight_pass(session, question=q, now=WEDNESDAY)
    assert "One question for you" in Path(stats["digest"]).read_text()


def test_dream_cycle_runs_the_proactive_passes(session):
    from memee.engine.dream import run_dream_cycle

    _failing(session)
    _theme(session)      # aging would erode a lone old memory; a theme is stable
    stats = run_dream_cycle(session)
    assert stats["insight_items"] >= 1
    assert stats["insight_digest"]
    assert stats["interview_question"]
    assert stats["profile_synth"] in ("not_due", "no_endpoint", "skipped")
    assert session.query(InterviewQuestion).count() == 1
    assert session.query(InsightEvent).count() >= 1


def test_dream_cycle_proactive_switches_off(session, monkeypatch):
    from memee.engine.dream import run_dream_cycle

    _failing(session)
    _theme(session)
    monkeypatch.setenv("MEMEE_DREAM_INSIGHT", "0")
    monkeypatch.setenv("MEMEE_DREAM_INTERVIEW", "0")
    monkeypatch.setenv("MEMEE_PROFILE_SYNTH", "0")
    stats = run_dream_cycle(session)
    assert stats["insight_items"] == 0 and stats["interview_question"] is None
    assert stats["profile_synth"] == "disabled"
    assert session.query(InterviewQuestion).count() == 0
    assert session.query(InsightEvent).count() == 0


# ── SessionStart notice ───────────────────────────────────────────────────


def test_notice_surfaces_an_insight_once(session):
    _failing(session)
    first = proactive.session_start_notice(session, now=WEDNESDAY)
    assert first and "Use library X" in first
    assert proactive.session_start_notice(session, now=WEDNESDAY) is None
    # …and once the cooldown passes and it is still true, it is mentioned again.
    later = WEDNESDAY + timedelta(days=proactive.SURFACE_COOLDOWN_DAYS + 1)
    assert "Use library X" in proactive.session_start_notice(session, now=later)


def test_notice_caps_at_two_insights(session):
    for i in range(4):
        _failing(session, title=f"Failing lesson number {i} for tests")
    out = proactive.session_start_notice(session, now=WEDNESDAY)
    assert out.count("is failing") == proactive.SESSION_MAX_INSIGHTS
    again = proactive.session_start_notice(session, now=WEDNESDAY)
    assert again.count("is failing") == 2        # the next two, not the same two
    assert not set(out.splitlines()) & set(again.splitlines()[1:])


def test_notice_respects_ack_and_snooze(session):
    m = _failing(session)
    insight.ack(session, m.id[:8])
    assert proactive.session_start_notice(session, now=WEDNESDAY) is None

    m2 = _failing(session, title="Other failing lesson for snooze test")
    insight.snooze(session, m2.id[:8], days=30)
    assert proactive.session_start_notice(session, now=WEDNESDAY) is None
    # The snooze runs out → the item is eligible again.
    for row in session.query(InsightEvent).filter(InsightEvent.status == "snoozed"):
        row.until = datetime.now(timezone.utc) - timedelta(days=1)
    session.commit()
    assert "Other failing lesson" in proactive.session_start_notice(session, now=WEDNESDAY)


def test_notice_question_pointer_once_a_day_without_the_question_text(session):
    _old_confident(session)
    q = interview.next_question(session)
    assert q
    first = proactive.session_start_notice(session, now=WEDNESDAY)
    assert first == "1 question waiting — memee interview"
    assert q["question"] not in first
    assert proactive.session_start_notice(session, now=WEDNESDAY) is None
    tomorrow = WEDNESDAY + timedelta(days=1)
    assert proactive.session_start_notice(session, now=tomorrow) == first


def test_notice_leaves_themes_to_the_digest(session):
    _theme(session)
    assert insight.generate_insight(session)["themes"]
    assert proactive.session_start_notice(session, now=WEDNESDAY) is None
    stats = proactive.run_insight_pass(session, now=WEDNESDAY)
    assert "came up" in Path(stats["digest"]).read_text()


def test_notice_never_mints_a_question(session):
    _old_confident(session)
    assert proactive.session_start_notice(session, now=WEDNESDAY) is None
    assert session.query(InterviewQuestion).count() == 0


def test_notice_switches(session, monkeypatch):
    _failing(session)
    monkeypatch.setenv("MEMEE_QUIET", "1")
    assert proactive.session_start_notice(session, now=WEDNESDAY) is None
    monkeypatch.delenv("MEMEE_QUIET")
    monkeypatch.setenv("MEMEE_SESSION_NOTICE", "0")
    assert proactive.session_start_notice(session, now=WEDNESDAY) is None
    monkeypatch.delenv("MEMEE_SESSION_NOTICE")
    assert proactive.session_start_notice(session, now=WEDNESDAY)


def _brief(args, payload):
    return CliRunner().invoke(
        cli, ["brief", "--format", "compact", "--fast", *args],
        input=json.dumps(payload),
    )


def test_brief_cli_notice_only_at_session_start(cli_session):
    _failing(cli_session)
    prompt = _brief([], {"hook_event_name": "UserPromptSubmit", "prompt": "fix parsing"})
    assert "Memee noticed" not in prompt.output
    bare = _brief([], {"hook_event_name": "UserPromptSubmit"})
    assert "Memee noticed" not in bare.output
    # None of that consumed the notice:
    start = _brief([], {"hook_event_name": "SessionStart"})
    assert "Memee noticed" in start.output and "Use library X" in start.output
    again = _brief([], {"hook_event_name": "SessionStart"})
    assert "Memee noticed" not in again.output


def test_brief_cli_human_run_does_not_consume_the_notice(cli_session):
    _failing(cli_session)
    human = CliRunner().invoke(cli, ["brief", "--format", "compact", "--fast"])
    assert "Memee noticed" not in human.output
    assert proactive.session_start_notice(cli_session, now=WEDNESDAY)


# ── weekly profile synthesis ──────────────────────────────────────────────


def _episodes(session, n=8):
    for i in range(n):
        record_episode(
            session, f"Worked on the quarterly planning deck, pass {i}",
            "Rewrote the deck in short bullet form and sent it before noon.",
            realm="project",
        )


def _reply(*proposals):
    return json.dumps({"proposals": list(proposals)})


GOOD = {
    "kind": "profile", "topic": "status_updates",
    "title": "Prefers short bullet-form planning updates",
    "content": "Repeatedly rewrites planning material into short bullets and "
               "sends it early in the day.",
    "tags": ["style"],
}


@pytest.fixture
def endpoint(monkeypatch):
    monkeypatch.setenv("MEMEE_LLM_BASE_URL", "http://llm.invalid/v1")
    seen = {"calls": 0}

    def install(reply):
        def fake(messages, **kw):
            seen["calls"] += 1
            seen["messages"] = messages
            if isinstance(reply, Exception):
                raise reply
            return reply

        monkeypatch.setattr("memee.engine.session_llm.call_llm", fake)

    seen["install"] = install
    return seen


def test_synth_due_gating(session):
    assert profile_synth.due(session, SUNDAY) == (True, "scheduled")
    assert profile_synth.due(session, WEDNESDAY) == (False, "not_the_day")


def test_synth_day_env(session, monkeypatch):
    monkeypatch.setenv("MEMEE_PROFILE_SYNTH_DAY", "wed")
    assert profile_synth.due(session, WEDNESDAY)[0] is True
    assert profile_synth.due(session, SUNDAY)[0] is False
    monkeypatch.setenv("MEMEE_PROFILE_SYNTH_DAY", "any")
    assert profile_synth.due(session, WEDNESDAY)[0] is True


def test_synth_skips_without_an_endpoint(session):
    _episodes(session)
    out = profile_synth.run_profile_synthesis(session, now=SUNDAY)
    assert out["status"] == "no_endpoint"
    assert session.query(Memory).filter(Memory.status == STATUS_STAGED).count() == 0


def test_synth_skips_off_day_and_when_disabled(session, endpoint, monkeypatch):
    _episodes(session)
    endpoint["install"](_reply(GOOD))
    assert profile_synth.run_profile_synthesis(session, now=WEDNESDAY)["status"] == "not_due"
    assert endpoint["calls"] == 0
    monkeypatch.setenv("MEMEE_PROFILE_SYNTH", "0")
    assert profile_synth.run_profile_synthesis(session, now=SUNDAY)["status"] == "disabled"


def test_synth_thin_evidence_does_not_call_the_model(session, endpoint):
    _episodes(session, n=2)
    endpoint["install"](_reply(GOOD))
    out = profile_synth.run_profile_synthesis(session, now=SUNDAY)
    assert out["status"] == "thin_evidence" and endpoint["calls"] == 0


def test_synth_stages_personal_proposals_never_live(session, endpoint):
    _episodes(session)
    endpoint["install"](_reply(GOOD))
    out = profile_synth.run_profile_synthesis(session, now=SUNDAY)
    assert out["status"] == "done" and out["staged"] == 1
    row = session.query(Memory).filter(
        Memory.title == GOOD["title"]).one()
    assert row.status == STATUS_STAGED
    assert row.realm == "personal"
    assert profile_synth.PROPOSAL_TAG in row.tags
    assert "topic:status_updates" in row.tags
    # not in circulation anywhere
    live = session.query(Memory).filter(Memory.status == STATUS_ACTIVE).all()
    assert row not in live


def test_synth_runs_once_a_week(session, endpoint):
    _episodes(session)
    endpoint["install"](_reply(GOOD))
    profile_synth.run_profile_synthesis(session, now=SUNDAY)
    again = profile_synth.run_profile_synthesis(session, now=SUNDAY + timedelta(hours=3))
    assert again["status"] == "not_due" and again["reason"] == "already_ran_this_week"
    assert endpoint["calls"] == 1


def test_synth_catches_up_a_missed_week(session, endpoint):
    _episodes(session)
    endpoint["install"](_reply())
    profile_synth.run_profile_synthesis(session, now=SUNDAY)
    nine_later = SUNDAY + timedelta(days=9)           # a Tuesday
    assert profile_synth.due(session, nine_later) == (True, "catch_up")


def test_synth_dedupes_against_existing_profile(session, endpoint):
    _episodes(session)
    set_fact(session, "work_style", GOOD["content"])
    endpoint["install"](_reply(GOOD, dict(GOOD, topic="work_style",
                                          title="Another title that is long enough")))
    out = profile_synth.run_profile_synthesis(session, now=SUNDAY)
    assert out["staged"] == 0 and out["duplicates"] == 2
    assert session.query(Memory).filter(Memory.status == STATUS_STAGED).count() == 0


def test_synth_duplicate_of_a_live_memory_is_skipped_not_merged(session, endpoint):
    _episodes(session)
    live = Memory(
        type="observation", title=GOOD["title"], content=GOOD["content"],
        tags=["style"], realm="personal",
    )
    session.add(live)
    session.commit()
    body_before = live.content
    endpoint["install"](_reply(GOOD))
    out = profile_synth.run_profile_synthesis(session, now=SUNDAY)
    assert out["staged"] == 0
    session.refresh(live)
    assert live.content == body_before


def test_synth_drops_hard_blocked_content(session, endpoint):
    _episodes(session)
    bad = dict(GOOD, title="Passport details for travel bookings",
               content="Passport number: 123456789 used for travel bookings, "
                       "stored as a profile fact.")
    endpoint["install"](_reply(bad))
    out = profile_synth.run_profile_synthesis(session, now=SUNDAY)
    assert out["staged"] == 0
    assert session.query(Memory).filter(Memory.status == STATUS_STAGED).count() == 0


def test_synth_redacts_secrets_before_the_model_sees_them(session, endpoint):
    session.add(Memory(
        type="observation", title="Deploy notes with a pasted token here",
        content="Used key sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUV while testing.",
        tags=["deploy"], realm="personal",
    ))
    session.commit()
    _episodes(session)
    endpoint["install"](_reply())
    profile_synth.run_profile_synthesis(session, now=SUNDAY)
    prompt = json.dumps(endpoint["messages"])
    assert "ABCDEFGHIJKLMNOPQRSTUV" not in prompt


def test_synth_endpoint_down_or_garbage_degrades(session, endpoint):
    _episodes(session)
    endpoint["install"](RuntimeError("Connection reset"))
    assert profile_synth.run_profile_synthesis(
        session, now=SUNDAY)["status"] == "llm_unavailable"
    endpoint["install"]("sorry, no json here")
    out = profile_synth.run_profile_synthesis(session, now=SUNDAY, force=True)
    assert out["status"] == "done" and out["proposed"] == 0


def test_synth_dry_run_writes_nothing_and_keeps_the_week(session, endpoint):
    _episodes(session)
    endpoint["install"](_reply(GOOD))
    out = profile_synth.run_profile_synthesis(session, now=SUNDAY, dry_run=True)
    assert out["titles"] == [GOOD["title"]] and out["staged"] == 0
    assert session.query(Memory).filter(Memory.status == STATUS_STAGED).count() == 0
    assert profile_synth.due(session, SUNDAY)[0] is True


def test_synth_proposals_are_held_by_auto_promotion(session, endpoint):
    """The unattended stage_auto pass must never put a personal proposal live."""
    from memee.engine.stage_auto import auto_stage

    _episodes(session)
    endpoint["install"](_reply(GOOD))
    profile_synth.run_profile_synthesis(session, now=SUNDAY)
    row = session.query(Memory).filter(Memory.title == GOOD["title"]).one()
    row.created_at = SUNDAY - timedelta(days=30)
    session.commit()
    report = auto_stage(session, apply=True, now=SUNDAY)
    assert report["promoted"] == 0
    session.refresh(row)
    assert row.status == STATUS_STAGED


def test_profile_synthesize_cli_dry_run(cli_session, endpoint):
    _episodes(cli_session)
    endpoint["install"](_reply(GOOD))
    res = CliRunner().invoke(cli, ["profile", "synthesize", "--dry-run", "--force"])
    assert res.exit_code == 0, res.output
    assert "would stage" in res.output and GOOD["title"] in res.output


# ── staging review ────────────────────────────────────────────────────────


def test_list_pen_and_personal_withheld(session):
    _staged(session)
    _staged(session, title="Personal observation about daily habits",
            realm="personal")
    shared = stage_review.list_pen(session)
    assert shared["total"] == 1 and shared["personal_withheld"] == 1
    owner = stage_review.list_pen(session, include_personal=True)
    assert owner["total"] == 2 and owner["personal_withheld"] == 0
    card = owner["items"][0]
    assert {"hash", "title", "content", "quality", "source", "realm"} <= set(card)


def test_decide_keep_promotes_with_audit(session):
    from memee.storage.models import AuditEvent

    m = _staged(session)
    res = stage_review.decide(session, m.id[:8], "keep")
    assert res["status"] == "kept"
    session.refresh(m)
    assert m.status == STATUS_ACTIVE
    assert session.query(AuditEvent).filter_by(action="promote_staged").count() == 1
    again = stage_review.decide(session, m.id, "keep")
    assert again["status"] == "not_staged"


def test_decide_drop_deletes_with_tombstone(session):
    from memee.storage.models import AuditEvent

    m = _staged(session)
    mid = m.id
    res = stage_review.decide(session, mid, "d")
    assert res["status"] == "dropped"
    assert session.get(Memory, mid) is None
    assert session.query(AuditEvent).filter_by(action="delete", memory_id=mid).count() == 1


def test_decide_edit_applies_then_keeps_and_refuses_thin_edits(session):
    m = _staged(session)
    thin = stage_review.decide(session, m.id, "edit", title="short")
    assert thin["status"] == "rejected"
    session.refresh(m)
    assert m.status == STATUS_STAGED and m.title != "short"

    ok = stage_review.decide(
        session, m.id, "edit", title="Prefers brief written status updates",
        content="Writes status updates in two or three lines, never long reports.",
    )
    assert ok["status"] == "kept" and ok["edited"] is True
    session.refresh(m)
    assert m.status == STATUS_ACTIVE and m.title.startswith("Prefers brief")


def test_decide_unknown_invalid_and_personal_gate(session):
    assert stage_review.decide(session, "deadbeef", "keep")["status"] == "unknown"
    m = _staged(session, realm="personal")
    assert stage_review.decide(session, m.id, "maybe")["status"] == "invalid"
    gated = stage_review.decide(session, m.id, "keep", include_personal=False)
    assert gated["status"] == "unknown"
    session.refresh(m)
    assert m.status == STATUS_STAGED
    assert stage_review.decide(session, m.id, "keep")["status"] == "kept"


def test_stage_review_cli_loop(cli_session):
    a = _staged(cli_session, title="First staged memory for the review loop")
    b = _staged(cli_session, title="Second staged memory for the review loop")
    c = _staged(cli_session, title="Third staged memory for the review loop")
    ids = (a.id, b.id, c.id)
    # newest first: c, b, a  → keep c, drop b, skip a
    res = CliRunner().invoke(cli, ["stage", "review"], input="k\nd\ns\n")
    assert res.exit_code == 0, res.output
    assert "kept 1" in res.output and "dropped 1" in res.output
    assert "skipped 1" in res.output and "1 still in the pen" in res.output
    cli_session.expire_all()
    assert cli_session.get(Memory, ids[2]).status == STATUS_ACTIVE
    assert cli_session.get(Memory, ids[1]) is None
    assert cli_session.get(Memory, ids[0]).status == STATUS_STAGED


def test_stage_review_cli_quit_edit_and_empty(cli_session):
    res = CliRunner().invoke(cli, ["stage", "review"])
    assert "empty" in res.output
    m = _staged(cli_session)
    out = CliRunner().invoke(
        cli, ["stage", "review"],
        input="e\nPrefers brief written status updates\n"
              "Writes status updates in two or three lines.\n",
    )
    assert out.exit_code == 0, out.output
    cli_session.expire_all()
    assert cli_session.get(Memory, m.id).status == STATUS_ACTIVE
    m2 = _staged(cli_session, title="Another staged memory to quit on")
    quit_ = CliRunner().invoke(cli, ["stage", "review"], input="q\n")
    assert "Stopped" in quit_.output
    cli_session.expire_all()
    assert cli_session.get(Memory, m2.id).status == STATUS_STAGED


def test_stage_review_cli_batch_limit_and_no_personal(cli_session):
    for i in range(3):
        _staged(cli_session, title=f"Staged memory number {i} for batch test")
    p = _staged(cli_session, title="Personal staged memory for the batch test",
                realm="personal")
    res = CliRunner().invoke(cli, ["stage", "review", "-n", "2", "--no-personal"],
                             input="s\ns\n")
    assert "reviewing 2" in res.output
    assert "Personal staged" not in res.output


# ── MCP surface ───────────────────────────────────────────────────────────


@pytest.fixture
def mcp_session(cli_session):
    return cli_session


def _run(coro):
    return json.loads(asyncio.run(coro))


def test_mcp_stage_tools_roundtrip(mcp_session):
    m = _staged(mcp_session)
    listing = _run(ms.stage_list(limit=5))
    assert listing["total"] == 1 and listing["items"][0]["id"] == m.id
    res = _run(ms.stage_decide(m.id[:8], "keep"))
    assert res["status"] == "kept"
    assert _run(ms.stage_list())["total"] == 0


def test_mcp_stage_tools_gate_personal(mcp_session):
    m = _staged(mcp_session, realm="personal")
    listing = _run(ms.stage_list())
    assert listing["total"] == 0 and listing["personal_withheld"] == 1
    assert _run(ms.stage_decide(m.id, "keep"))["status"] == "unknown"
    assert _run(ms.stage_decide(m.id, "keep", include_personal=True))["status"] == "kept"


def test_mcp_interview_ask_and_answer(mcp_session):
    nothing = _run(ms.interview())
    assert nothing["status"] == "nothing_to_ask"

    m = _old_confident(mcp_session)
    asked = _run(ms.interview())
    assert asked["status"] == "question" and asked["question"]
    verdict = _run(ms.interview(answer="no longer"))
    assert verdict["status"] == "invalidated"
    assert verdict["memory_id"] == m.id


def test_mcp_interview_skip_and_disabled(mcp_session, monkeypatch):
    _old_confident(mcp_session)
    asked = _run(ms.interview())
    skipped = _run(ms.interview(answer="skip", question_id=asked["id"]))
    assert skipped["status"] == "skipped"
    monkeypatch.setenv("MEMEE_INTERVIEW", "0")
    assert _run(ms.interview())["status"] == "disabled"
    assert _run(ms.interview(answer="x"))["status"] == "disabled"
