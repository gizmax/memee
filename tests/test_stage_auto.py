"""Staging auto-promotion, the junk filter, and the unattended-worker upgrades.

Covers (A) ``memee stage auto`` / the dream pass, (B) the regex correction
miner staging its guesses + ``memee stage purge-junk``, (C) the concurrent,
time-budgeted ``--drain --until-empty`` worker and (D) nightly context
pruning. No test calls a real LLM: ``session_llm.call_llm`` and
``llm_extract.health_check`` are the monkeypatch seams.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from click.testing import CliRunner

from memee.cli import cli
from memee.engine import session_llm, stage_auto
from memee.engine.stage_auto import auto_stage, junk_reason, purge_junk
from memee.engine.transcript import (
    Turn,
    extract_candidates,
    learn_from_transcript,
)
from memee.storage.models import AuditEvent, ContextBlob, Memory, SessionLearnQueue
from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


def _mk(
    session,
    title="Verify regression tests by reintroducing the bug",
    content="A regression test that never failed proves nothing; reintroduce "
            "the bug once and watch it go red before trusting the test.",
    *,
    status=STATUS_STAGED,
    quality=4.8,
    age_days=10,
    type="lesson",
    tags=("testing",),
    base=NOW,
    source_agent="dream",
    **fields,
) -> Memory:
    m = Memory(
        type=type, title=title, content=content, tags=list(tags),
        status=status, quality_score=quality, source_type="llm",
        source_agent=source_agent, confidence_score=0.4,
        created_at=base - timedelta(days=age_days),
        **fields,
    )
    session.add(m)
    session.commit()
    return m


def _decisions(report):
    return {d["id"]: d["decision"] for d in report["details"]}


# ── A: the junk filter ────────────────────────────────────────────────────


def _correction(utterance, reply="Ok, looking."):
    return (
        f"Correction raised during the session:\n{utterance}\n\n"
        f"What the agent did in response:\n{reply}"
    )


@pytest.mark.parametrize("utterance", [
    "proc dela tolik malo fps?",
    "back z history nefunguje, mrkni",
    "mrkni na screen, nejaka chyba",
    "why is the build so slow today? it was fine yesterday",
])
def test_raw_chat_utterances_are_junk(utterance):
    title = utterance.split(".")[0][:60]
    assert junk_reason(title, _correction(utterance), "lesson", strict=True) == "raw-utterance"


def test_a_correction_with_a_stated_reason_is_not_junk():
    text = "Never call requests.post without a timeout because the worker hangs forever"
    assert junk_reason(text[:50], _correction(text), "lesson", strict=True) is None
    dashed = "Do not mock the database in these tests — mocks hid a broken migration"
    assert junk_reason(dashed[:50], _correction(dashed), "lesson", strict=True) is None


def test_terse_prohibition_survives_unless_strict():
    text = "Ne, nikdy nespouštěj server na portu 8080, používej 7877."
    assert junk_reason(text[:40], _correction(text), "anti_pattern") is None
    assert junk_reason(text[:40], _correction(text), "anti_pattern", strict=True) == "raw-utterance"


def test_llm_lessons_are_not_junk_and_stubs_questions_urls_are():
    assert junk_reason(
        "Don't use git status as a verification method",
        "git status shows the tree, not whether the fix works; run the test.",
    ) is None
    assert junk_reason("Why does it hang?", "Because of the lock held in the queue worker.") == "question"
    assert junk_reason("https://example.com/page", "Long enough body " * 5) == "url-title"
    assert junk_reason("Use a timeout", "Always set one.") == "stub"


# ── A: the policy ─────────────────────────────────────────────────────────


def test_eligible_row_is_promoted_with_audit_and_stays_a_hypothesis(session):
    m = _mk(session)
    report = auto_stage(session, apply=True, now=NOW)

    assert report["promoted"] == 1
    session.refresh(m)
    assert m.status == STATUS_ACTIVE
    assert m.maturity == "hypothesis"
    event = (
        session.query(AuditEvent)
        .filter(AuditEvent.memory_id == m.id, AuditEvent.action == "promote_staged")
        .one()
    )
    assert event.actor_agent == "auto-promote"
    assert any(e.get("type") == "auto_promote" and e.get("reason") for e in m.evidence_chain)


def test_dry_run_changes_nothing_but_reports_the_decision(session):
    m = _mk(session)
    report = auto_stage(session, apply=False, now=NOW)

    assert report["dry_run"] is True
    assert report["promoted"] == 1
    assert _decisions(report)[m.id] == "promote"
    session.refresh(m)
    assert m.status == STATUS_STAGED
    assert session.query(AuditEvent).filter_by(action="promote_staged").count() == 0


@pytest.mark.parametrize("fields, why", [
    ({"age_days": 2}, "too-new"),
    ({"quality": 3.9}, "low-quality"),
    ({"has_conflict": True}, "conflict"),
    ({"realm": "personal"}, "personal-realm"),
    ({"sensitivity": "confidential"}, "elevated-sensitivity"),
])
def test_ineligible_rows_are_held(session, fields, why):
    m = _mk(session, **fields)
    report = auto_stage(session, apply=True, now=NOW)

    assert report["promoted"] == 0 and report["held"] == 1
    assert report["details"][0]["reason"].startswith(why)
    session.refresh(m)
    assert m.status == STATUS_STAGED


def test_thresholds_follow_the_environment(session, monkeypatch):
    _mk(session, age_days=3, quality=3.5)
    assert auto_stage(session, now=NOW)["promoted"] == 0
    monkeypatch.setenv("MEMEE_STAGE_AUTO_DAYS", "2")
    monkeypatch.setenv("MEMEE_STAGE_AUTO_MIN_QUALITY", "3")
    assert auto_stage(session, now=NOW)["promoted"] == 1


def test_duplicate_of_an_active_memory_is_merged_not_promoted(session):
    existing = _mk(session, status=STATUS_ACTIVE)
    staged = _mk(
        session,
        content="Reintroduce the bug once so the regression test fails first, "
                "then trust it.",
    )
    staged_id = staged.id

    report = auto_stage(session, apply=True, now=NOW)

    assert report["merged"] == 1 and report["promoted"] == 0
    assert session.get(Memory, staged_id) is None
    session.refresh(existing)
    assert existing.merge_count == 1
    assert "Reintroduce the bug once" in existing.content
    actions = {e.action for e in session.query(AuditEvent).filter(AuditEvent.memory_id == staged_id)}
    assert "delete" in actions and "promote_staged" not in actions


def test_junk_is_held_by_default_and_dropped_only_with_the_flag(session):
    junk = _mk(session, title="Why does it hang?", content="Because of the lock held in the queue worker.")
    assert auto_stage(session, apply=True, now=NOW)["dropped"] == 0
    assert session.get(Memory, junk.id).status == STATUS_STAGED

    report = auto_stage(session, apply=True, drop_stale=True, now=NOW)
    assert report["dropped"] == 1
    assert session.get(Memory, junk.id) is None


def test_stale_unqualified_rows_are_dropped_only_with_the_flag(session):
    old = _mk(session, quality=2.0, age_days=90)
    young = _mk(session, title="Another low scoring lesson row", quality=2.0, age_days=20)
    assert auto_stage(session, apply=True, now=NOW)["dropped"] == 0
    report = auto_stage(session, apply=True, drop_stale=True, now=NOW)
    assert report["dropped"] == 1
    assert session.get(Memory, old.id) is None
    assert session.get(Memory, young.id) is not None


def test_active_rows_are_never_touched(session):
    m = _mk(session, status=STATUS_ACTIVE, quality=1.0, age_days=500)
    auto_stage(session, apply=True, drop_stale=True, now=NOW)
    assert session.get(Memory, m.id) is not None


# ── A2: duplicates inside the pen, staged embeddings ──────────────────────


def _vec(seed: int, dim: int = 256) -> list[float]:
    v = [0.0] * dim
    v[seed % dim] = 1.0
    return v


def test_semantic_duplicates_inside_the_pen_promote_once(session):
    """Two staged rows, lexically different, same vector (fake embedder):
    the higher-quality one is promoted, the other folds into it."""
    keeper = _mk(
        session, title="calc.py error contract: raise ValueError on bad input",
        content="calc.py functions raise ValueError for malformed input instead of "
                "returning None, because callers never checked the None.",
        tags=("python", "calc"), quality=4.9, age_days=8, embedding=_vec(1),
    )
    dupe = _mk(
        session, title="Error convention for the calculator module",
        content="The calculator raises ValueError on invalid arguments; returning "
                "None silently broke the callers that forgot to check it.",
        tags=("errors",), quality=4.5, age_days=9, embedding=_vec(1),
    )
    dupe_id = dupe.id
    report = auto_stage(session, apply=True, now=NOW)

    assert report["promoted"] == 1
    assert report["merged"] == 1 and report["merged_in_pen"] == 1
    session.refresh(keeper)
    assert keeper.status == STATUS_ACTIVE
    assert session.get(Memory, dupe_id) is None
    assert "returning None silently broke" in keeper.content
    merge = next(d for d in report["details"] if d["id"] == dupe_id)
    assert merge["reason"] == "duplicate-staged-semantic"


def test_lexical_duplicates_inside_the_pen_keep_the_best_one(session):
    low = _mk(session, quality=4.2, age_days=12)
    high = _mk(
        session, quality=4.9, age_days=8,
        content="Reintroduce the bug once and watch the new test go red before "
                "you trust it; a test that never failed proves nothing.",
    )
    low_id = low.id
    report = auto_stage(session, apply=False, now=NOW)  # dry run first
    assert _decisions(report) == {low_id: "merge", high.id: "promote"}
    assert session.get(Memory, low_id) is not None

    report = auto_stage(session, apply=True, now=NOW)
    assert report["promoted"] == 1 and report["merged_in_pen"] == 1
    assert session.get(Memory, low_id) is None


def test_pen_dedup_never_merges_across_realms_or_blocked_rows(session):
    pro = _mk(session, embedding=_vec(3))
    personal = _mk(
        session, title="A different title about my own regression habits",
        realm="personal", embedding=_vec(3),
    )
    report = auto_stage(session, apply=True, now=NOW)
    assert report["merged"] == 0
    assert session.get(Memory, personal.id).status == STATUS_STAGED
    assert session.get(Memory, pro.id).status == STATUS_ACTIVE


def test_needs_human_is_counted_and_reported(session):
    _mk(session, title="One personal lesson that waits for review", realm="personal")
    _mk(session, title="One confidential lesson that waits for review",
        sensitivity="confidential")
    _mk(session, title="One brand new lesson that only waits for time", age_days=1)
    report = auto_stage(session, now=NOW)
    assert report["held"] == 3 and report["needs_human"] == 2
    assert "2 waiting for a human" in stage_auto.format_auto_report(report)


def test_dream_embeds_staged_rows_without_promoting_them(session, monkeypatch):
    from memee.engine import embeddings
    from memee.engine.dream import run_dream_cycle

    monkeypatch.setattr(
        embeddings, "embed_memory_text",
        lambda title, content, tags=None, **k: _vec(len(title)),
    )
    m = _mk(session, age_days=1, base=datetime.now(timezone.utc))  # too new: stays staged
    assert m.embedding is None
    stats = run_dream_cycle(session)
    session.refresh(m)
    assert m.embedding and m.status == STATUS_STAGED
    assert stats["staged_embedded"] >= 1


# ── A: CLI, dream, visibility ─────────────────────────────────────────────


def _patch_db(tmp_path, monkeypatch):
    db_path = tmp_path / "stage-auto.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    return db_path


def _seed_cli_db(tmp_path, monkeypatch, **kw):
    _patch_db(tmp_path, monkeypatch)
    from memee.storage.database import get_session, init_db

    s = get_session(init_db())
    m = _mk(s, base=datetime.now(timezone.utc), age_days=30, **kw)
    mid = m.id
    s.close()
    return mid


def test_cli_stage_auto_dry_run_then_apply(tmp_path, monkeypatch):
    from memee.storage.database import get_session, init_db

    mid = _seed_cli_db(tmp_path, monkeypatch)

    dry = CliRunner().invoke(cli, ["stage", "auto"])
    assert dry.exit_code == 0, dry.output
    assert "DRY RUN" in dry.output and "1 promoted" in dry.output

    s = get_session(init_db())
    assert s.get(Memory, mid).status == STATUS_STAGED
    s.close()

    applied = CliRunner().invoke(cli, ["stage", "auto", "--apply", "--json"])
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output.strip().splitlines()[-1])["promoted"] == 1
    s = get_session(init_db())
    assert s.get(Memory, mid).status == STATUS_ACTIVE
    s.close()


def test_status_and_session_start_briefing_mention_the_backlog(session):
    from memee.engine.router import smart_briefing

    assert "waiting in staging" not in smart_briefing(session)
    _mk(session)
    _mk(session, title="Second staged lesson about something else")

    brief = smart_briefing(session)
    assert "2 lessons waiting in staging" in brief
    # Never on a per-prompt briefing: only SessionStart has no task yet.
    assert "waiting in staging" not in smart_briefing(session, task="write unit tests for the uploader")
    backlog = stage_auto.staged_backlog(session)
    assert backlog["count"] == 2


def test_cli_status_shows_the_backlog(tmp_path, monkeypatch):
    _seed_cli_db(tmp_path, monkeypatch)
    result = CliRunner().invoke(cli, ["status"])
    assert result.exit_code == 0
    assert "Staging: 1 lesson waiting" in result.output


def test_dream_runs_auto_promotion_and_honours_the_kill_switch(session, monkeypatch):
    from memee.engine.dream import run_dream_cycle

    monkeypatch.setenv("MEMEE_STAGE_AUTO", "0")
    off = _mk(session)
    stats = run_dream_cycle(session)
    assert stats["staged_promoted"] == 0
    assert session.get(Memory, off.id).status == STATUS_STAGED

    monkeypatch.delenv("MEMEE_STAGE_AUTO")
    # created_at is 10 days before the fixed NOW; real "now" is later still.
    stats = run_dream_cycle(session)
    assert stats["staged_promoted"] == 1
    assert session.get(Memory, off.id).status == STATUS_ACTIVE


# ── B: the regex miner stages, and junk is purged ─────────────────────────


def _write_transcript(tmp_path, lines):
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def _line(role, text, **extra):
    payload = {"type": role, "message": {"role": role, "content": text}}
    payload.update(extra)
    return json.dumps(payload)


def test_regex_corrections_are_staged_markers_stay_live(session, tmp_path):
    path = _write_transcript(tmp_path, [
        _line("user", "Add a retry to the uploader in uploader.py", sessionId="s-1"),
        _line("assistant", [{"type": "text", "text": "Added a retry loop in uploader.py."}]),
        _line("user", "No, never call requests.post without a timeout in uploader.py "
                      "because the worker hangs forever and the queue backs up."),
        _line("assistant", [{"type": "text", "text": "Set timeout=10 on every call."}]),
        _line("user", "memee: pytest fixtures that touch $HOME must redirect it to "
                      "tmp_path, otherwise the suite corrupts the developer's real home."),
    ])
    report = learn_from_transcript(session, path)

    assert report["staged"] == 1 and report["recorded"] == 1
    by_type = {m.type: m for m in session.query(Memory).all()}
    assert by_type["anti_pattern"].status == STATUS_STAGED
    assert by_type["lesson"].status == STATUS_ACTIVE


def test_chat_complaints_are_not_mined_at_all(session, tmp_path):
    path = _write_transcript(tmp_path, [
        _line("user", "Make the history screen open from the status bar", sessionId="s-2"),
        _line("assistant", [{"type": "text", "text": "Done, it opens now."}]),
        _line("user", "proc dela tolik malo fps? vcera delal vice, nejaka chyba"),
        _line("assistant", [{"type": "text", "text": "Measuring it."}]),
    ])
    turns = [
        Turn(role="user", text="Make the history screen open from the status bar"),
        Turn(role="assistant", text="Done."),
        Turn(role="user", text="proc dela tolik malo fps? vcera delal vice, nejaka chyba"),
        Turn(role="assistant", text="Measuring it."),
    ]
    assert [c for c in extract_candidates(turns) if c.kind == "memory"] == []
    report = learn_from_transcript(session, path)
    assert session.query(Memory).count() == 0
    assert report["staged"] == 0


def _live_junk(session, utterance, *, type="lesson", maturity="hypothesis"):
    title = utterance.split(".")[0][:60]
    return _mk(
        session, title=title, content=_correction(utterance),
        status=STATUS_ACTIVE, type=type, source_agent="session-learn",
        maturity=maturity, tags=("misc",),
    )


def test_purge_junk_catches_miner_junk_and_nothing_legitimate(session):
    junk = [
        _live_junk(session, "proc dela tolik malo fps? vcera delal vice"),
        _live_junk(session, "back z history nefunguje, mrkni"),
        _live_junk(session, "oprav chyby, zaroven oprav fleet-run, ten nemuze nikdy blokovat",
                   type="anti_pattern", maturity="tested"),
    ]
    legit = [
        _live_junk(session, "Never call requests.post without a timeout because the worker hangs"),
        _mk(session, status=STATUS_ACTIVE, source_agent="cli"),  # human lesson
        _mk(session, title="Marker mined lesson about pinning versions",
            content="Pin versions of every dependency so the build is reproducible.",
            status=STATUS_ACTIVE, source_agent="session-learn"),
        _mk(session, title="Staged LLM lesson, not in circulation yet"),
    ]
    junk_ids = {m.id for m in junk}
    legit_ids = {m.id for m in legit}

    dry = purge_junk(session)
    assert {d["id"] for d in dry["details"]} == junk_ids
    assert dry["dry_run"] and dry["kept"] == 1
    assert all(session.get(Memory, i).maturity != "deprecated" for i in junk_ids)

    applied = purge_junk(session, apply=True)
    assert applied["matched"] == 3
    for i in junk_ids:
        m = session.get(Memory, i)
        assert m.maturity == "deprecated"
        assert "junk" in m.deprecated_reason
        assert session.query(AuditEvent).filter_by(memory_id=i, action="deprecate").count() == 1
    for i in legit_ids:
        assert session.get(Memory, i).maturity != "deprecated"

    # Idempotent: already-deprecated rows are not examined again.
    assert purge_junk(session, apply=True)["scanned"] == 1


def test_purge_junk_hard_delete_leaves_a_tombstone(session):
    m = _live_junk(session, "mrkni na screen, nejaka chyba")
    mid = m.id
    purge_junk(session, apply=True, purge=True)
    assert session.get(Memory, mid) is None
    assert session.query(AuditEvent).filter_by(memory_id=mid, action="delete").count() == 1


def test_cli_purge_junk_dry_run_and_apply(tmp_path, monkeypatch):
    _patch_db(tmp_path, monkeypatch)
    from memee.storage.database import get_session, init_db

    s = get_session(init_db())
    mid = _live_junk(s, "back z history nefunguje, mrkni").id
    s.close()

    dry = CliRunner().invoke(cli, ["stage", "purge-junk"])
    assert dry.exit_code == 0 and "DRY RUN" in dry.output and "1 junk" in dry.output
    applied = CliRunner().invoke(cli, ["stage", "purge-junk", "--apply"])
    assert applied.exit_code == 0 and "DEPRECATED" in applied.output
    s = get_session(init_db())
    assert s.get(Memory, mid).maturity == "deprecated"
    s.close()


# ── C: the drain worker ───────────────────────────────────────────────────


def _queue(session, tmp_path, n):
    paths = []
    for i in range(n):
        p = tmp_path / f"t{i}.jsonl"
        p.write_text(
            "\n".join([
                _line("user", f"Set up the deploy pipeline number {i} for the uploader.",
                      sessionId=f"sess-{i}", cwd=str(tmp_path)),
                _line("assistant", [{"type": "text", "text": "Configured the pipeline to deploy on push."}]),
                _line("user", "Looks good, ship it once staging is green for a while."),
                _line("assistant", [{"type": "text", "text": "Done. Prod deploy now gates on staging health."}]),
            ]) + "\n",
            encoding="utf-8",
        )
        session_llm.enqueue_session(
            session, session_id=f"sess-{i}", transcript_path=str(p),
            cwd="/proj/queue-test", project="/proj/queue-test",
        )
        paths.append(p)
    return paths


def _empty_reply(*a, **k):
    return json.dumps({"items": []})


def test_until_empty_drains_past_the_limit(session, tmp_path, monkeypatch):
    _queue(session, tmp_path, 9)
    monkeypatch.setattr(session_llm, "call_llm", _empty_reply)

    plain = session_llm.drain(session, limit=2)
    assert plain["processed"] == 2

    report = session_llm.drain(session, limit=2, until_empty=True, concurrency=3)
    assert report["processed"] == 7
    assert session.query(SessionLearnQueue).filter_by(status="pending").count() == 0


def test_drain_runs_llm_calls_concurrently(session, tmp_path, monkeypatch):
    _queue(session, tmp_path, 4)
    state = {"live": 0, "peak": 0}
    lock = threading.Lock()

    def slow(*a, **k):
        with lock:
            state["live"] += 1
            state["peak"] = max(state["peak"], state["live"])
        time.sleep(0.15)
        with lock:
            state["live"] -= 1
        return json.dumps({"items": []})

    monkeypatch.setattr(session_llm, "call_llm", slow)
    report = session_llm.drain(session, limit=4, concurrency=4)
    assert report["processed"] == 4
    assert state["peak"] >= 2

    state.update(live=0, peak=0)
    _queue_again = _queue  # fresh rows with new ids
    for i in range(4):
        session.query(SessionLearnQueue).filter_by(session_id=f"sess-{i}").delete()
    session.commit()
    _queue_again(session, tmp_path, 3)
    session_llm.drain(session, limit=3, concurrency=1)
    assert state["peak"] == 1


def test_max_seconds_stops_new_work_and_leaves_rows_pending(session, tmp_path, monkeypatch):
    _queue(session, tmp_path, 6)

    def slow(*a, **k):
        time.sleep(0.2)
        return json.dumps({"items": []})

    monkeypatch.setattr(session_llm, "call_llm", slow)
    report = session_llm.drain(
        session, limit=1, until_empty=True, concurrency=1, max_seconds=0.3,
    )
    assert 1 <= report["processed"] < 6
    assert report["budget_exhausted"] is True
    pending = session.query(SessionLearnQueue).filter_by(status="pending").count()
    assert pending == 6 - report["processed"]


def test_drain_still_stages_items_through_the_threaded_path(session, tmp_path, monkeypatch):
    _queue(session, tmp_path, 3)
    n = {"i": 0}

    def reply(*a, **k):
        n["i"] += 1
        return json.dumps({"items": [{
            "type": "lesson",
            "title": f"Prod deploy gates on staging health check {threading.get_ident()}-{n['i']}",
            "content": "Deploying to prod before staging is green turned a flaky test "
                       "into an outage; gate on the staging health check for five minutes.",
            "tags": ["deploy"],
        }]})

    monkeypatch.setattr(session_llm, "call_llm", reply)
    report = session_llm.drain(session, limit=3, concurrency=3)
    assert report["staged"] == 3
    assert session.query(Memory).filter_by(status=STATUS_STAGED).count() >= 1


def test_vanished_transcript_is_failed_without_touching_the_llm(session, tmp_path, monkeypatch):
    paths = _queue(session, tmp_path, 1)
    paths[0].unlink()
    called = []
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: called.append(1) or "{}")
    report = session_llm.drain(session, limit=5, until_empty=True)
    assert report["failed"] == 1 and not called
    assert session.query(SessionLearnQueue).one().status == session_llm.STATUS_FAILED


def test_default_concurrency_comes_from_settings(monkeypatch):
    from memee.config import settings

    assert settings.session_llm_max_concurrent == 4


def test_cli_until_empty_exits_zero_at_once_when_the_endpoint_is_down(tmp_path, monkeypatch):
    _patch_db(tmp_path, monkeypatch)
    from memee.engine import llm_extract
    from memee.storage.database import get_session, init_db

    s = get_session(init_db())
    _queue(s, tmp_path, 2)
    s.close()
    monkeypatch.setattr(
        llm_extract, "probe_endpoint",
        lambda ep, **k: llm_extract.ProbeResult(False, "unreachable: test"),
    )

    def boom(*a, **k):
        raise AssertionError("drain must not run when the endpoint is down")

    monkeypatch.setattr(session_llm, "drain", boom)
    result = CliRunner().invoke(cli, ["learn", "--drain", "--until-empty"])
    assert result.exit_code == 0
    assert "endpoint down" in result.output


def test_cli_until_empty_drains_when_the_endpoint_is_up(tmp_path, monkeypatch):
    _patch_db(tmp_path, monkeypatch)
    from memee.engine import llm_extract
    from memee.storage.database import get_session, init_db

    s = get_session(init_db())
    _queue(s, tmp_path, 3)
    s.close()
    monkeypatch.setattr(
        llm_extract, "probe_endpoint", lambda ep, **k: llm_extract.ProbeResult(True),
    )
    monkeypatch.setattr(session_llm, "call_llm", _empty_reply)

    result = CliRunner().invoke(
        cli, ["learn", "--drain", "--until-empty", "--max-seconds", "30", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output.strip().splitlines()[-1])["processed"] == 3


def test_endpoint_alive_falls_back_to_the_secondary(monkeypatch):
    from memee.engine import llm_extract

    seen = []

    def probe(ep, *, timeout=None):
        seen.append(ep.base_url)
        return llm_extract.ProbeResult(ep.base_url == "http://fallback.invalid/v1")

    monkeypatch.setattr(llm_extract, "probe_endpoint", probe)
    ep = session_llm.endpoint_alive(
        base_url="http://primary.invalid/v1",
        fallback_base_url="http://fallback.invalid/v1",
    )
    assert ep and ep.role == "fallback" and ep.base_url == "http://fallback.invalid/v1"
    assert seen == ["http://primary.invalid/v1", "http://fallback.invalid/v1"]


def test_dream_drain_default_limit_is_fifty(session, tmp_path, monkeypatch):
    import memee.config as config
    from memee.engine.dream import run_dream_cycle

    monkeypatch.setattr(config.settings, "session_llm_base_url", "http://llm.invalid/v1")
    monkeypatch.delenv("MEMEE_DREAM_DRAIN_LIMIT", raising=False)
    _queue(session, tmp_path, 3)
    seen = {}
    from memee.engine import llm_extract

    monkeypatch.setattr(
        llm_extract, "probe_endpoint", lambda ep, **k: llm_extract.ProbeResult(True),
    )

    def fake_drain(sess, *, limit, agent, endpoint):
        seen["limit"] = limit
        return {"items_staged": 0}

    monkeypatch.setattr(session_llm, "drain", fake_drain)
    run_dream_cycle(session)
    assert seen["limit"] == 50


# ── D: nightly context pruning ────────────────────────────────────────────


def _blob(session, title, *, days_old, project="/proj/a", session_id=""):
    from memee.storage.models import utcnow

    b = ContextBlob(
        title=title, content="parked work", project=project, status="open",
        session_id=session_id or None,
        created_at=utcnow() - timedelta(days=days_old),
        updated_at=utcnow() - timedelta(days=days_old),
    )
    session.add(b)
    session.commit()
    return b


def test_dream_prunes_stale_and_superseded_contexts(session, monkeypatch):
    from memee.engine.dream import run_dream_cycle

    monkeypatch.delenv("MEMEE_DREAM_CONTEXT_PRUNE", raising=False)
    monkeypatch.setenv("MEMEE_CONTEXT_MAX_AGE_DAYS", "14")
    old = _blob(session, "Ancient handoff nobody resolved", days_old=40)
    t1 = _blob(session, "Harbor Forge: first attempt", days_old=2)
    t2 = _blob(session, "Harbor Forge: second attempt", days_old=1)
    fresh = _blob(session, "Unrelated fresh handoff", days_old=1, project="/proj/b")

    stats = run_dream_cycle(session)

    assert stats["contexts_aged_out"] == 1
    assert stats["contexts_superseded"] == 1
    for b in (old, t1, t2, fresh):
        session.refresh(b)
    assert old.status == "resolved" and old.resolved_reason.startswith("aged out")
    assert t1.status == "resolved" and t1.resolved_reason.startswith("superseded")
    assert t2.status == "open" and fresh.status == "open"
    actions = {e.action for e in session.query(AuditEvent)}
    assert {"context_age_out", "context_supersede"} <= actions


def test_dream_context_prune_kill_switch(session, monkeypatch):
    from memee.engine.dream import run_dream_cycle

    monkeypatch.setenv("MEMEE_DREAM_CONTEXT_PRUNE", "0")
    old = _blob(session, "Ancient handoff nobody resolved", days_old=40)
    stats = run_dream_cycle(session)
    assert stats["contexts_aged_out"] == 0
    session.refresh(old)
    assert old.status == "open"
