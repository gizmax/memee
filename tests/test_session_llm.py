"""Session write-back, part 2 — the LLM extractor that runs OUT of the hook.

``engine/session_llm.py`` is the worker half of session write-back: the
SessionEnd hook enqueues a cheap row (no network call, exit 0 always); a
separate worker (``memee learn --drain``) condenses the transcript, calls a
local LLM, and stages what survives the quality gate. These tests never call
a real LLM — every test that exercises ``drain`` monkeypatches
``session_llm.call_llm`` with a canned reply or a raised
``llm_extract.LLMError``.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from memee.cli import cli
from memee.engine import session_llm
from memee.engine.llm_extract import LLMError
from memee.storage.models import AuditEvent, Memory, SessionLearnQueue
from memee.storage.staging import STATUS_STAGED


def _line(role: str, text, **extra) -> str:
    payload = {"type": role, "message": {"role": role, "content": text}}
    payload.update(extra)
    return json.dumps(payload)


def _write_transcript(tmp_path, lines, name="session.jsonl") -> str:
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


@pytest.fixture
def transcript(tmp_path) -> str:
    """A plain, substantive session — nothing correction-shaped in it, so
    it exercises condense_transcript's "quiet session" fallback."""
    return _write_transcript(tmp_path, [
        _line("user", "Set up the deploy pipeline for the uploader service.",
              sessionId="sess-quiet-1", cwd=str(tmp_path)),
        _line("assistant", [
            {"type": "text",
             "text": "Configured the pipeline to run tests then deploy to "
                     "staging on every push to main."},
        ]),
        _line("user", "Looks good, ship it to prod too once staging is green."),
        _line("assistant", [
            {"type": "text",
             "text": "Done. Prod deploy now gates on the staging health "
                     "check passing for five minutes."},
        ]),
    ])


def _reply(items: list[dict]) -> str:
    return json.dumps({"items": items})


ONE_LESSON = [{
    "type": "lesson",
    "title": "Prod deploy gates on staging health for five minutes",
    "content": "Chosen so a bad staging deploy never auto-promotes; WHY: "
               "catches regressions before they reach prod traffic.",
    "tags": ["deploy", "ci"],
    "confidence": 0.7,
}]


# ── enqueue_session ───────────────────────────────────────────────────────


def test_enqueue_creates_a_pending_row(session, tmp_path):
    row = session_llm.enqueue_session(
        session, session_id="sess-1",
        transcript_path=str(tmp_path / "a.jsonl"),
        cwd="/proj/session-llm", project="/proj/session-llm",
    )
    assert row is not None
    assert row.status == session_llm.STATUS_PENDING
    assert row.attempts == 0
    assert session.query(SessionLearnQueue).count() == 1


def test_enqueue_is_idempotent_per_session_id(session, tmp_path):
    first = session_llm.enqueue_session(
        session, session_id="sess-dupe",
        transcript_path=str(tmp_path / "a.jsonl"), cwd="/proj/session-llm",
    )
    second = session_llm.enqueue_session(
        session, session_id="sess-dupe",
        transcript_path=str(tmp_path / "different-path.jsonl"), cwd="/proj/session-llm",
    )
    assert first.id == second.id
    assert session.query(SessionLearnQueue).count() == 1


def test_enqueue_skips_scratch_working_dirs(session, tmp_path, monkeypatch):
    """tmp_path lives under the platform temp dir: a scratch workspace."""
    from memee.config import settings

    assert session_llm.enqueue_session(
        session, session_id="sess-scratch",
        transcript_path=str(tmp_path / "a.jsonl"), cwd=str(tmp_path),
    ) is None
    assert session.query(SessionLearnQueue).count() == 0

    monkeypatch.setattr(settings, "learn_skip_scratch", False)
    assert session_llm.enqueue_session(
        session, session_id="sess-scratch",
        transcript_path=str(tmp_path / "a.jsonl"), cwd=str(tmp_path),
    ) is not None


def test_enqueue_skips_paths_matching_the_exclude_globs(session, tmp_path, monkeypatch):
    from memee.config import settings

    home = tmp_path / "isolated-home"
    monkeypatch.setattr(
        settings, "learn_exclude_paths", "~/.fleet-selftest/*, /srv/synthetic",
    )
    monkeypatch.setattr(settings, "learn_skip_scratch", False)
    cases = {
        str(home / ".fleet-selftest" / "2026-11-14" / "good"): False,
        "/srv/synthetic": False,
        "/srv/synthetic/run-3": False,
        "/srv/synthetic-other": True,
        "/proj/real-work": True,
        "": True,
    }
    for i, (cwd, queued) in enumerate(cases.items()):
        row = session_llm.enqueue_session(
            session, session_id=f"sess-ex-{i}", transcript_path="/t.jsonl", cwd=cwd,
        )
        assert (row is not None) is queued, cwd
    assert session_llm.excluded_session_dir("/srv/synthetic/x") == "exclude:/srv/synthetic"


def test_enqueue_without_a_session_id_is_a_noop(session, tmp_path):
    row = session_llm.enqueue_session(
        session, session_id="", transcript_path=str(tmp_path / "a.jsonl"),
    )
    assert row is None
    assert session.query(SessionLearnQueue).count() == 0


def test_learn_from_transcript_enqueues_the_session(session, transcript):
    from memee.engine.transcript import learn_from_transcript

    learn_from_transcript(session, transcript)
    rows = session.query(SessionLearnQueue).all()
    assert len(rows) == 1
    assert rows[0].session_id == "sess-quiet-1"
    assert rows[0].status == session_llm.STATUS_PENDING


def test_learn_from_transcript_enqueue_is_idempotent_across_reruns(session, transcript):
    from memee.engine.transcript import learn_from_transcript

    learn_from_transcript(session, transcript)
    learn_from_transcript(session, transcript)
    assert session.query(SessionLearnQueue).count() == 1


# ── condense_transcript ────────────────────────────────────────────────


def test_condense_prefers_corrections_and_final_summary(tmp_path):
    path = _write_transcript(tmp_path, [
        _line("user", "Add caching to the fetcher.", sessionId="s1"),
        _line("assistant", [{"type": "text", "text": "Added an LRU cache."}]),
        _line("user", "No, never use an unbounded LRU here — it OOMs on "
                      "large responses. Use a size-capped cache instead."),
        _line("assistant", [{"type": "text",
                              "text": "Switched to a 256-entry capped cache."}]),
        _line("assistant", [{"type": "text",
                              "text": "Final summary: capped the cache at 256 "
                                      "entries and added a regression test."}]),
    ])
    condensed, turns = session_llm.condense_transcript(path)
    assert turns == 5
    assert "unbounded LRU" in condensed
    assert "Final summary" in condensed


def test_condense_falls_back_to_a_sample_when_nothing_stands_out(transcript):
    condensed, turns = session_llm.condense_transcript(transcript)
    assert condensed
    assert turns == 4


def test_condense_empty_transcript_is_empty(tmp_path):
    path = tmp_path / "empty.jsonl"
    path.write_text("", encoding="utf-8")
    condensed, turns = session_llm.condense_transcript(str(path))
    assert condensed == ""
    assert turns == 0


# ── parse_items ───────────────────────────────────────────────────────────


def test_parse_items_accepts_a_clean_reply():
    items = session_llm.parse_items(_reply(ONE_LESSON))
    assert len(items) == 1
    assert items[0]["type"] == "lesson"
    assert items[0]["title"].startswith("Prod deploy")


def test_parse_items_tolerates_a_thinking_model_preamble():
    raw = "Let me think about this...\n\n" + _reply(ONE_LESSON) + "\n\nDone."
    items = session_llm.parse_items(raw)
    assert len(items) == 1


def test_parse_items_on_garbage_is_empty():
    assert session_llm.parse_items("not json at all, sorry") == []
    assert session_llm.parse_items("") == []


def test_parse_items_drops_items_with_no_real_content():
    items = session_llm.parse_items(_reply([
        {"type": "lesson", "title": "x", "content": "y"},  # too short a title
        {"type": "lesson", "title": "", "content": "content but no title"},
        {"type": "weird_type", "title": "A perfectly good title here",
         "content": "And perfectly good content explaining why."},
    ]))
    # "x"/"y" both pass the non-empty check but are absurdly short — still,
    # the function does not itself enforce a length floor (the quality gate
    # does that downstream); what it DOES enforce is title != content and
    # non-empty. So the first two are the interesting cases:
    titles = [i["title"] for i in items]
    assert "" not in titles
    # An unknown type falls back to "lesson" rather than being dropped.
    assert any(i["type"] == "lesson" and "perfectly good" in i["title"] for i in items)


def test_parse_items_caps_at_three_by_default_env_tunable(monkeypatch):
    many = [
        {"type": "fact", "title": f"Fact number {i} about the setup",
         "content": f"Content describing fact {i} in enough detail."}
        for i in range(10)
    ]
    monkeypatch.delenv("MEMEE_SESSION_LLM_MAX_ITEMS", raising=False)
    assert len(session_llm.parse_items(_reply(many))) == 3
    monkeypatch.setenv("MEMEE_SESSION_LLM_MAX_ITEMS", "5")
    assert len(session_llm.parse_items(_reply(many))) == 5
    monkeypatch.setenv("MEMEE_SESSION_LLM_MAX_ITEMS", "junk")
    assert len(session_llm.parse_items(_reply(many))) == 3
    # The prompt names the same cap the parser enforces.
    monkeypatch.setenv("MEMEE_SESSION_LLM_MAX_ITEMS", "2")
    system = session_llm.build_messages("x")[0]["content"]
    assert "0 to 2 items" in system


# ── drain: the happy path ─────────────────────────────────────────────────


def test_drain_stages_a_recorded_item(session, transcript, monkeypatch):
    session_llm.enqueue_session(
        session, session_id="sess-happy", transcript_path=transcript,
        cwd="/proj/uploader", project="/proj/uploader",
    )
    monkeypatch.setattr(
        session_llm, "call_llm", lambda *a, **k: _reply(ONE_LESSON)
    )

    report = session_llm.drain(session, limit=5)

    assert report["processed"] == 1
    assert report["staged"] == 1
    assert report["items_staged"] == 1

    row = session.query(SessionLearnQueue).one()
    assert row.status == session_llm.STATUS_DONE
    assert row.items_recorded == 1

    mem = session.query(Memory).filter(Memory.type == "lesson").one()
    assert mem.status == STATUS_STAGED
    assert mem.source_type == "llm"
    assert mem.source_session == "sess-happy"

    events = session.query(AuditEvent).filter(AuditEvent.memory_id == mem.id).all()
    assert any(e.action == "record" for e in events)


def test_drain_staged_memory_is_hidden_from_normal_search(session, transcript, monkeypatch):
    from memee.storage.staging import active_memories

    session_llm.enqueue_session(
        session, session_id="sess-hidden", transcript_path=transcript,
    )
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: _reply(ONE_LESSON))
    session_llm.drain(session, limit=5)

    assert session.query(Memory).count() == 1
    assert active_memories(session.query(Memory)).count() == 0


def test_drain_decision_and_fact_types_map_to_valid_memory_types(session, tmp_path, monkeypatch):
    path = _write_transcript(tmp_path, [
        _line("user", "Should we use Postgres or SQLite for this service?",
              sessionId="sess-decide"),
        _line("assistant", [{"type": "text",
                              "text": "Went with Postgres for concurrent writes."}]),
    ])
    session_llm.enqueue_session(session, session_id="sess-decide", transcript_path=path)
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: _reply([
        {"type": "decision", "title": "Chose Postgres over SQLite for this service",
         "content": "Needed concurrent writes from multiple workers; SQLite's "
                    "single-writer lock would have serialized them."},
        {"type": "fact", "title": "The service runs behind a Tailscale-only endpoint",
         "content": "No public ingress is configured; only tailnet peers can reach it."},
    ]))

    report = session_llm.drain(session, limit=5)
    assert report["items_staged"] == 2
    types = {m.type for m in session.query(Memory).all()}
    assert types == {"decision", "observation"}


def test_drain_anti_pattern_creates_antipattern_row(session, tmp_path, monkeypatch):
    from memee.storage.models import AntiPattern

    path = _write_transcript(tmp_path, [
        _line("user", "Don't retry a POST without an idempotency key.",
              sessionId="sess-ap"),
        _line("assistant", [{"type": "text", "text": "Added an idempotency key."}]),
    ])
    session_llm.enqueue_session(session, session_id="sess-ap", transcript_path=path)
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: _reply([{
        "type": "anti_pattern",
        "title": "Retrying a POST without an idempotency key double-charges",
        "content": "A retried POST can be replayed by the server before the "
                   "first response returns, causing a duplicate side effect.",
        "trigger": "A POST is retried after a timeout with no idempotency key.",
        "consequence": "The operation (e.g. a charge) can be applied twice.",
        "alternative": "Always send a per-request idempotency key on POST retries.",
    }]))

    session_llm.drain(session, limit=5)
    mem = session.query(Memory).filter(Memory.type == "anti_pattern").one()
    ap = session.query(AntiPattern).filter_by(memory_id=mem.id).one()
    assert "idempotency key" in ap.trigger.lower() or "idempotency key" in ap.consequence.lower()


# ── drain: robustness ──────────────────────────────────────────────────────


def test_drain_endpoint_down_stays_queued_with_backoff(session, transcript, monkeypatch):
    def _boom(*a, **k):
        raise LLMError("Connection reset by peer")

    monkeypatch.setattr(session_llm, "call_llm", _boom)
    session_llm.enqueue_session(
        session, session_id="sess-down", transcript_path=transcript,
    )

    report = session_llm.drain(session, limit=5, max_attempts=5)
    assert report["retried"] == 1
    assert report["failed"] == 0
    assert session.query(Memory).count() == 0

    row = session.query(SessionLearnQueue).one()
    assert row.status == session_llm.STATUS_PENDING
    assert row.attempts == 1
    assert row.next_attempt_at is not None
    assert row.last_error and "Connection reset" in row.last_error


def test_drain_backed_off_job_is_not_retried_before_its_time(session, transcript, monkeypatch):
    calls = {"n": 0}

    def _boom(*a, **k):
        calls["n"] += 1
        raise LLMError("down")

    monkeypatch.setattr(session_llm, "call_llm", _boom)
    session_llm.enqueue_session(session, session_id="sess-backoff", transcript_path=transcript)

    session_llm.drain(session, limit=5)
    assert calls["n"] == 1

    # Immediately draining again (same "now") must not retry — it isn't due.
    report = session_llm.drain(session, limit=5)
    assert report["processed"] == 0
    assert calls["n"] == 1


def test_drain_gives_up_after_max_attempts(session, transcript, monkeypatch):
    from datetime import datetime, timedelta, timezone

    def _boom(*a, **k):
        raise LLMError("down")

    monkeypatch.setattr(session_llm, "call_llm", _boom)
    session_llm.enqueue_session(session, session_id="sess-giveup", transcript_path=transcript)

    now = datetime.now(timezone.utc)
    for i in range(3):
        session_llm.drain(session, limit=5, max_attempts=3, now=now)
        now = now + timedelta(hours=2)

    row = session.query(SessionLearnQueue).one()
    assert row.status == session_llm.STATUS_FAILED
    assert row.attempts == 3


def test_drain_malformed_json_is_treated_as_empty_not_a_failure(session, transcript, monkeypatch):
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: "I cannot help with that.")

    session_llm.enqueue_session(session, session_id="sess-garbage", transcript_path=transcript)
    report = session_llm.drain(session, limit=5)

    assert report["failed"] == 0
    assert report["retried"] == 0
    assert report["empty"] == 1
    row = session.query(SessionLearnQueue).one()
    assert row.status == session_llm.STATUS_DONE
    assert row.items_recorded == 0
    assert session.query(Memory).count() == 0


def test_drain_zero_items_is_a_normal_outcome(session, transcript, monkeypatch):
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: _reply([]))
    session_llm.enqueue_session(session, session_id="sess-nothing", transcript_path=transcript)

    report = session_llm.drain(session, limit=5)
    assert report["empty"] == 1
    assert session.query(SessionLearnQueue).one().status == session_llm.STATUS_DONE


def test_drain_missing_transcript_file_fails_immediately(session, tmp_path, monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(
        session_llm, "call_llm",
        lambda *a, **k: called.__setitem__("n", called["n"] + 1) or _reply([]),
    )
    session_llm.enqueue_session(
        session, session_id="sess-gone",
        transcript_path=str(tmp_path / "does-not-exist.jsonl"),
    )
    report = session_llm.drain(session, limit=5)
    assert report["failed"] == 1
    assert called["n"] == 0  # never even tried to call the LLM
    assert session.query(SessionLearnQueue).one().status == session_llm.STATUS_FAILED


def test_drain_is_idempotent_per_session_a_done_job_is_not_reprocessed(
    session, transcript, monkeypatch
):
    calls = {"n": 0}

    def _fake(*a, **k):
        calls["n"] += 1
        return _reply(ONE_LESSON)

    monkeypatch.setattr(session_llm, "call_llm", _fake)
    session_llm.enqueue_session(session, session_id="sess-once", transcript_path=transcript)

    session_llm.drain(session, limit=5)
    session_llm.drain(session, limit=5)
    assert calls["n"] == 1
    assert session.query(Memory).count() == 1


def test_drain_respects_session_filter(session, transcript, tmp_path, monkeypatch):
    other = _write_transcript(tmp_path, [
        _line("user", "Unrelated other session about something else entirely.",
              sessionId="s2"),
        _line("assistant", [{"type": "text", "text": "Handled it."}]),
    ], name="other.jsonl")
    session_llm.enqueue_session(session, session_id="sess-a", transcript_path=transcript)
    session_llm.enqueue_session(session, session_id="sess-b", transcript_path=other)
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: _reply([]))

    report = session_llm.drain(session, limit=5, session_filter="sess-a")
    assert report["processed"] == 1
    rows = {r.session_id: r.status for r in session.query(SessionLearnQueue).all()}
    assert rows["sess-a"] == session_llm.STATUS_DONE
    assert rows["sess-b"] == session_llm.STATUS_PENDING


# ── drain: privacy / realm handling ────────────────────────────────────────


def test_drain_hard_blocked_item_is_never_stored(session, transcript, monkeypatch):
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: _reply([{
        "type": "fact",
        "title": "The operator's passport number for travel booking",
        "content": "Passport number: 123456789, needed for the booking form.",
    }]))
    session_llm.enqueue_session(session, session_id="sess-blocked", transcript_path=transcript)

    report = session_llm.drain(session, limit=5)
    assert report["items_staged"] == 0
    assert session.query(Memory).count() == 0
    # The job still completes — a rejected item is not a retryable failure.
    assert session.query(SessionLearnQueue).one().status == session_llm.STATUS_DONE


def test_drain_personal_content_classifies_as_personal_realm(session, transcript, monkeypatch):
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: _reply([{
        "type": "fact",
        "title": "My wife's birthday is coming up next month",
        "content": "My wife's birthday reminder: get a gift before the 14th.",
    }]))
    session_llm.enqueue_session(session, session_id="sess-personal", transcript_path=transcript)
    session_llm.drain(session, limit=5)

    mem = session.query(Memory).one()
    assert mem.realm == "personal"


def test_drain_redacts_secrets_before_storing(session, transcript, monkeypatch):
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: _reply([{
        "type": "fact",
        "title": "The staging API key rotation schedule was documented",
        "content": "api_key=sk-ant-abcdef1234567890abcdef1234567890 rotates monthly.",
    }]))
    session_llm.enqueue_session(session, session_id="sess-secret", transcript_path=transcript)
    session_llm.drain(session, limit=5)

    mem = session.query(Memory).first()
    assert mem is not None
    assert "sk-ant-abcdef1234567890abcdef1234567890" not in mem.content
    assert "[REDACTED]" in mem.content


# ── drain: dry-run ──────────────────────────────────────────────────────


def test_drain_dry_run_writes_nothing(session, transcript, monkeypatch):
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: _reply(ONE_LESSON))
    session_llm.enqueue_session(session, session_id="sess-dry", transcript_path=transcript)

    report = session_llm.drain(session, limit=5, dry_run=True)
    assert report["dry_run"] is True
    assert report["staged"] == 1
    assert report["details"][0]["items"][0]["title"].startswith("Prod deploy")

    assert session.query(Memory).count() == 0
    row = session.query(SessionLearnQueue).one()
    assert row.status == session_llm.STATUS_PENDING
    assert row.attempts == 0


# ── CLI surface ─────────────────────────────────────────────────────────


def _patch_db(tmp_path, monkeypatch):
    db_path = tmp_path / "session-llm.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    return db_path


def test_cli_drain_reports_json(tmp_path, monkeypatch, transcript):
    _patch_db(tmp_path, monkeypatch)
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: _reply(ONE_LESSON))

    from memee.storage.database import get_session, init_db

    db = get_session(init_db())
    session_llm.enqueue_session(db, session_id="sess-cli", transcript_path=transcript)
    db.close()

    result = CliRunner().invoke(cli, ["learn", "--drain", "--json"])
    assert result.exit_code == 0
    report = json.loads(result.output.strip().splitlines()[-1])
    assert report["staged"] == 1


def test_cli_drain_dry_run_prints_without_writing(tmp_path, monkeypatch, transcript):
    _patch_db(tmp_path, monkeypatch)
    monkeypatch.setattr(session_llm, "call_llm", lambda *a, **k: _reply(ONE_LESSON))

    from memee.storage.database import get_session, init_db

    db = get_session(init_db())
    session_llm.enqueue_session(db, session_id="sess-cli-dry", transcript_path=transcript)
    db.close()

    result = CliRunner().invoke(cli, ["learn", "--drain", "--dry-run"])
    assert result.exit_code == 0
    assert "would stage" in result.output

    db2 = get_session(init_db())
    assert db2.query(Memory).count() == 0
    db2.close()


def test_cli_drain_never_fails_loudly_on_a_worker_exception(tmp_path, monkeypatch, transcript):
    _patch_db(tmp_path, monkeypatch)

    def _explode(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(session_llm, "call_llm", _explode)

    from memee.storage.database import get_session, init_db

    db = get_session(init_db())
    session_llm.enqueue_session(db, session_id="sess-explode", transcript_path=transcript)
    db.close()

    result = CliRunner().invoke(cli, ["learn", "--drain"])
    assert result.exit_code == 0


# ── Dream wiring ─────────────────────────────────────────────────────────


def test_dream_drains_only_when_an_endpoint_is_configured(session, monkeypatch):
    """The hook only enqueues; the nightly dream is what drains — but a
    default install (no explicit endpoint) must never reach for a network."""
    from memee.config import settings
    from memee.engine import dream, session_llm

    calls = []

    def fake_drain(sess, **kw):
        calls.append(kw)
        return {"items_staged": 3}

    from memee.engine import llm_extract

    probes = []
    monkeypatch.setattr(session_llm, "drain", fake_drain)
    monkeypatch.setattr(
        llm_extract, "probe_endpoint",
        lambda ep, **k: probes.append(ep) or llm_extract.ProbeResult(True),
    )

    monkeypatch.setattr(settings, "session_llm_base_url", "")
    stats = dream.run_dream_cycle(session)
    assert calls == []
    assert stats["session_lessons_staged"] == 0

    monkeypatch.setattr(settings, "session_llm_base_url", "http://llm.invalid/v1")
    # Empty queue: no probe, no drain.
    stats = dream.run_dream_cycle(session)
    assert calls == [] and probes == []

    session_llm.enqueue_session(
        session, session_id="sess-dream-1", transcript_path="/nonexistent.jsonl",
    )
    stats = dream.run_dream_cycle(session)
    assert len(calls) == 1 and len(probes) == 1
    assert calls[0]["endpoint"].base_url == "http://llm.invalid/v1"
    assert stats["session_lessons_staged"] == 3


def test_dream_skips_the_drain_when_the_endpoint_is_down(session, monkeypatch):
    """Phase 7 probes first; a down endpoint burns no attempts."""
    from memee.config import settings
    from memee.engine import dream, llm_extract, session_llm

    monkeypatch.setattr(settings, "session_llm_base_url", "http://llm.invalid/v1")
    monkeypatch.setattr(
        llm_extract, "probe_endpoint",
        lambda ep, **k: llm_extract.ProbeResult(False, "unreachable"),
    )
    monkeypatch.setattr(
        session_llm, "call_llm",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no LLM call")),
    )
    row = session_llm.enqueue_session(
        session, session_id="sess-dream-down", transcript_path="/nonexistent.jsonl",
    )
    stats = dream.run_dream_cycle(session)
    session.refresh(row)
    assert stats["session_llm_endpoint_down"] is True
    assert row.attempts == 0 and row.status == session_llm.STATUS_PENDING


def test_endpoint_defaults_fall_back_to_the_importer_llm(monkeypatch):
    """No machine-specific endpoint ships as a default."""
    from memee.config import Settings

    fresh = Settings()
    assert fresh.session_llm_base_url == ""
    assert fresh.session_llm_fallback_base_url == ""
    assert fresh.session_llm_model == ""
