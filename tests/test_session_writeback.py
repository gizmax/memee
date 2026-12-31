"""v2.4.21 (plan 2.1) — session write-back.

Three things had to become true for the loop to close:

1. ``memee learn --transcript`` mines a finished conversation, so a
   correction the operator made out loud survives the session.
2. ``post_task_review`` mints from a fix commit's *unmatched* hunks — the
   ones no existing memory explained. Matched hunks keep their old
   behaviour and are not re-learned.
3. A SessionEnd hook fires the transcript miner, idempotently, without
   touching the operator's own settings.json.

Everything mined goes through the quality gate at ``source="llm"``, so a
high rejection rate is the design: these tests assert that noise IS
rejected as firmly as they assert that signal is kept.
"""

from __future__ import annotations

import json
import logging

import pytest
from click.testing import CliRunner

from memee.cli import cli
from memee.engine.transcript import (
    extract_candidates,
    infer_tags,
    learn_from_transcript,
    parse_transcript,
)
from memee.storage.models import AuditEvent, ContextBlob, Memory


@pytest.fixture(autouse=True)
def _tmp_path_is_a_real_project(monkeypatch):
    """These sessions run in pytest's temp dir; do not treat it as scratch."""
    from memee.config import settings

    monkeypatch.setattr(settings, "learn_skip_scratch", False)
    monkeypatch.setenv("MEMEE_LEARN_SKIP_SCRATCH", "0")  # tests that reload config



# ── Synthetic transcript ────────────────────────────────────────────────


def _line(role: str, text, **extra) -> str:
    payload = {"type": role, "message": {"role": role, "content": text}}
    payload.update(extra)
    return json.dumps(payload)


CORRECTION = (
    "No, never call requests.post without a timeout in uploader.py — the "
    "worker hangs forever and the queue backs up behind it."
)
MARKER = (
    "memee: pytest fixtures that touch $HOME must redirect it to tmp_path, "
    "otherwise the suite writes into the developer's real home directory "
    "and corrupts the pack ledger."
)
HANDOFF = (
    "Done for now. Next steps: the uploader retry backoff is still linear "
    "and the integration test for the queue drain is not written yet. Pick "
    "up in uploader.py around line 120."
)


def _write_transcript(tmp_path, lines) -> str:
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


@pytest.fixture
def transcript(tmp_path) -> str:
    """A transcript containing one of each heuristic, plus noise."""
    return _write_transcript(tmp_path, [
        _line("user", "Add a retry to the uploader in uploader.py",
              sessionId="sess-abc-123", cwd=str(tmp_path)),
        _line("assistant", [
            {"type": "text",
             "text": "Added a retry loop around requests.post in uploader.py."},
        ]),
        _line("user", CORRECTION),
        _line("assistant", [
            {"type": "text",
             "text": "You are right. I set timeout=10 on every requests.post "
                     "call in uploader.py and added a regression test."},
        ]),
        # Tool traffic: a user-role turn made only of tool results.
        _line("user", [{"type": "tool_result", "content": "exit 0"}]),
        # Too short to title, and no marker: pure noise.
        _line("user", "ok"),
        _line("user", MARKER),
        _line("assistant", [{"type": "text", "text": HANDOFF}]),
    ])


# ── Parsing ─────────────────────────────────────────────────────────────


def test_parse_drops_tool_traffic_and_keeps_prose(transcript):
    turns = parse_transcript(transcript)
    assert [t.role for t in turns] == [
        "user", "assistant", "user", "assistant", "user", "user", "assistant",
    ]
    assert all(t.text.strip() for t in turns)
    assert not any("tool_result" in t.text for t in turns)


def test_parse_survives_a_truncated_final_line(tmp_path):
    """SessionEnd can read a transcript mid-write; a partial line is skipped."""
    path = tmp_path / "partial.jsonl"
    path.write_text(
        _line("user", "Something complete here") + "\n{\"type\": \"user\", \"mess",
        encoding="utf-8",
    )
    turns = parse_transcript(path)
    assert len(turns) == 1


def test_parse_of_a_missing_file_returns_nothing(tmp_path):
    assert parse_transcript(tmp_path / "nope.jsonl") == []


def test_system_reminders_are_stripped(tmp_path):
    path = _write_transcript(tmp_path, [
        _line("user", "No, always pin the version <system-reminder>secret "
                      "harness noise</system-reminder>"),
    ])
    turns = parse_transcript(path)
    assert "harness noise" not in turns[0].text


# ── Heuristics ──────────────────────────────────────────────────────────


def test_three_heuristics_fire_on_the_synthetic_transcript(transcript):
    cands = extract_candidates(parse_transcript(transcript))
    by_heuristic = {c.heuristic: c for c in cands}
    assert set(by_heuristic) == {"correction", "marker", "handoff"}
    # A prohibition ("never") is an anti-pattern, not a lesson.
    assert by_heuristic["correction"].memory_type == "anti_pattern"
    assert by_heuristic["marker"].memory_type == "lesson"
    # The handoff goes to the context store, never through the gate.
    assert by_heuristic["handoff"].kind == "context"


def test_a_final_message_without_next_steps_is_not_a_handoff(tmp_path):
    path = _write_transcript(tmp_path, [
        _line("user", "Ship it"),
        _line("assistant", "All tests pass and the change is committed."),
    ])
    cands = extract_candidates(parse_transcript(path))
    assert not [c for c in cands if c.kind == "context"]


def test_harness_output_filed_under_the_user_role_is_not_mined(tmp_path):
    """Subagent reports and compaction summaries arrive as user turns.

    Mining them produced the funniest failure in development: Memee
    learning lessons from its own subagents' status blocks.
    """
    path = _write_transcript(tmp_path, [
        _line("user", "<task-notification><summary>never call the API "
                      "twice</summary></task-notification>"),
        _line("user", "This session is being continued from a previous "
                      "conversation. The user said: no, never do that."),
        _line("user", "<local-command-stdout>always green</local-command-stdout>"),
        _line("assistant", "Understood."),
    ])
    assert parse_transcript(path) == [] or extract_candidates(
        parse_transcript(path)
    ) == []


def test_a_long_task_brief_is_not_a_correction(tmp_path):
    """The largest false-positive class on 189 real transcripts.

    A 4 KB specification with "Do not …" in a constraints section is a
    brief, not a correction, and its first heading makes a terrible title.
    """
    brief = (
        "# Ticket: build the exporter\n\n## Context\n"
        + "Background prose that goes on. " * 60
        + "\n\nDo not commit anything.\n"
    )
    path = _write_transcript(tmp_path, [
        _line("user", brief),
        _line("assistant", "On it."),
    ])
    assert extract_candidates(parse_transcript(path)) == []


def test_a_marker_buried_deep_in_a_short_turn_is_not_a_correction(tmp_path):
    """Corrections lead with the correction; pastes bury the keyword."""
    from memee.engine.transcript import MAX_MARKER_OFFSET

    paste = (
        "done Authentication keys SSH myhost "
        "SHA256:bFFcb5AynGJtl6dnJi5Mniv82t7CgjAYOkSvT5S ed25519-key-2026 "
        "fingerprint verified against the printed card "
        "Never used, added 2026-01-02"
    )
    assert paste.index("Never") > MAX_MARKER_OFFSET
    path = _write_transcript(tmp_path, [
        _line("user", paste),
        _line("assistant", "Noted."),
    ])
    assert extract_candidates(parse_transcript(path)) == []

    # The same words, leading, are a correction.
    second = tmp_path / "leading"
    second.mkdir()
    leading = _write_transcript(second, [
        # A correction is reactive — it needs something to correct.
        _line("user", "Add the new key to authorized_keys."),
        _line("assistant", "Added the unused ed25519 key to authorized_keys."),
        _line("user", "Never add an unused SSH key to authorized_keys — "
                      "rotate the printed card instead."),
        _line("assistant", "Removed it."),
    ])
    assert extract_candidates(parse_transcript(leading))


def test_infer_tags_always_produces_at_least_one_tag(tmp_path):
    assert infer_tags("nothing recognisable here", project=str(tmp_path)) != []
    assert "python" in infer_tags("the bug is in uploader.py")
    assert "react" in infer_tags("", paths=["src/App.tsx"])


# ── Writing: gate, provenance, audit ────────────────────────────────────


def test_learn_records_correction_and_marker_and_parks_the_handoff(
    session, transcript
):
    report = learn_from_transcript(
        session, transcript, project="", agent="test-agent"
    )

    assert report["candidates"] == 3
    assert report["recorded"] + report["staged"] == 2
    assert report["contexts"] == 1

    memories = session.query(Memory).all()
    types = {m.type for m in memories}
    assert types == {"anti_pattern", "lesson"}
    # source="llm" → 0.5 × 0.8.
    assert all(m.source_type == "llm" for m in memories)
    assert all(abs(m.confidence_score - 0.4) < 1e-6 for m in memories)
    # Every memory carries at least one tag — the gate requires it.
    assert all(m.tags for m in memories)

    blob = session.query(ContextBlob).one()
    assert blob.status == "open"
    assert "queue drain" in blob.content
    # The handoff body is NOT a memory: it never went through the gate.
    assert not any("queue drain" in (m.content or "") for m in memories)


def test_provenance_and_audit_are_stamped_on_every_write(session, transcript):
    learn_from_transcript(session, transcript, agent="phone-claude")

    memories = session.query(Memory).all()
    assert {m.source_agent for m in memories} == {"phone-claude"}
    # The session id comes from the transcript when the caller has none.
    assert {m.source_session for m in memories} == {"sess-abc-123"}

    actions = [e.action for e in session.query(AuditEvent).all()]
    assert actions.count("record") == 2
    assert actions.count("context_write") == 1
    assert all(
        e.actor_session == "sess-abc-123"
        for e in session.query(AuditEvent).all()
    )


def test_noise_is_rejected_by_the_quality_gate(session, tmp_path):
    """A corrective marker is not enough — the gate still has to agree."""
    path = _write_transcript(tmp_path, [
        _line("user", "Wire the retry into the uploader."),
        _line("assistant", "Done — three retries with backoff."),
        # Long enough to title, but the gate rejects TODO-shaped content.
        _line("user", "no, never do that, todo: come back to this later"),
        _line("assistant", "Noted."),
        # Correction marker, but nothing behind it to title.
        _line("user", "ne, jinak"),
        _line("assistant", "OK."),
    ])
    report = learn_from_transcript(session, path)

    assert report["recorded"] == 0
    assert report["rejected"] >= 1
    assert session.query(Memory).count() == 0
    reasons = [
        issue
        for detail in report["details"]
        for issue in detail.get("issues", [])
    ]
    assert any("actionable" in r for r in reasons)


def test_an_empty_transcript_writes_nothing(session, tmp_path):
    path = tmp_path / "empty.jsonl"
    path.write_text("", encoding="utf-8")
    report = learn_from_transcript(session, path)
    assert report == {
        "transcript": str(path), "turns": 0, "candidates": 0,
        "recorded": 0, "staged": 0, "merged": 0, "rejected": 0, "flagged": 0,
        "contexts": 0, "cited": 0, "usage_credited": 0, "episodes": 0,
        "episodes_refused": 0, "details": [],
    }


def test_running_the_same_transcript_twice_dedups_through_the_gate(
    session, transcript
):
    learn_from_transcript(session, transcript)
    second = learn_from_transcript(session, transcript)
    assert second["recorded"] == 0
    assert second["merged"] >= 1
    assert session.query(Memory).count() == 2


# ── CLI surface ─────────────────────────────────────────────────────────


def _patch_db(tmp_path, monkeypatch):
    db_path = tmp_path / "writeback.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    return db_path


def test_cli_transcript_flag_reports_json(tmp_path, monkeypatch, transcript):
    _patch_db(tmp_path, monkeypatch)
    result = CliRunner().invoke(
        cli, ["learn", "--transcript", transcript, "--json"]
    )
    assert result.exit_code == 0
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["recorded"] + payload["staged"] == 2
    assert payload["contexts"] == 1


def test_cli_transcript_stdin_reads_the_hook_payload(
    tmp_path, monkeypatch, transcript
):
    """SessionEnd hands the command a JSON payload on stdin."""
    _patch_db(tmp_path, monkeypatch)
    payload = json.dumps({
        "session_id": "sess-from-hook",
        "transcript_path": transcript,
        "cwd": str(tmp_path),
    })
    result = CliRunner().invoke(
        cli, ["learn", "--transcript-stdin", "--json"], input=payload
    )
    assert result.exit_code == 0
    report = json.loads(result.output.strip().splitlines()[-1])
    assert report["recorded"] + report["staged"] == 2


@pytest.mark.parametrize("payload", ["", "not json", '{"session_id": "x"}'])
def test_cli_transcript_stdin_never_fails_loudly(
    tmp_path, monkeypatch, payload
):
    """A hook that raises is a hook the operator disables. Exit 0, log it."""
    _patch_db(tmp_path, monkeypatch)
    result = CliRunner().invoke(
        cli, ["learn", "--transcript-stdin"], input=payload
    )
    assert result.exit_code == 0
    assert result.output == ""

    from memee.cli import _learn_log_path

    log = _learn_log_path()
    assert log.exists()
    assert "no transcript_path" in log.read_text()


def test_cli_missing_transcript_file_exits_zero(tmp_path, monkeypatch):
    _patch_db(tmp_path, monkeypatch)
    result = CliRunner().invoke(
        cli, ["learn", "--transcript", str(tmp_path / "gone.jsonl")]
    )
    assert result.exit_code == 0
    assert "not found" in result.output


# ── Auto episodes: the timeline fills itself ────────────────────────────
#
# A real brain had zero episodes because nobody types `memee episode record`.
# Every finished session already IS an episode — task, wrap-up, project,
# date — so the SessionEnd miner mints exactly one. These tests pin the four
# rules that keep it from minting garbage: triviality, idempotency, the hard
# blocklist, and "harness output is never the title".


def test_a_real_session_mints_exactly_one_episode(session, transcript, tmp_path):
    from memee.storage.models import Episode

    report = learn_from_transcript(
        session, transcript, project=str(tmp_path), agent="test-agent"
    )
    assert report["episodes"] == 1

    episodes = session.query(Episode).all()
    assert len(episodes) == 1
    ep = episodes[0]
    # Title = the first substantive USER turn — the session's task.
    assert ep.title == "Add a retry to the uploader in uploader.py"
    # Summary = the last substantive ASSISTANT turn — the natural wrap-up.
    assert ep.summary.startswith("Done for now.")
    assert ep.project == str(tmp_path)
    assert ep.actor == "test-agent"
    assert ep.occurred_at is not None
    # The handoff it parked and the memories it kept are both accounted for.
    blob = session.query(ContextBlob).one()
    assert f"[ctx:{blob.id[:8]}]" in ep.summary
    assert "2 memories recorded" in ep.summary
    assert {"type": "context", "id": blob.id} in ep.refs
    assert {"type": "session", "id": "sess-abc-123"} in ep.refs
    # And the report says so, for `memee learn --transcript`'s receipt.
    from memee.engine.transcript import format_learn_report

    assert "1 episode" in format_learn_report(report)


def test_the_episode_dates_itself_from_the_transcript(session, tmp_path):
    """The session happened when the transcript says, not when the hook ran."""
    from memee.storage.models import Episode

    path = _write_transcript(tmp_path, [
        _line("user", "Rewrite the exporter so it streams instead of buffering",
              sessionId="sess-dated", timestamp="2026-08-30T10:00:00.000Z"),
        _line("assistant", "Switched the exporter to a generator pipeline.",
              timestamp="2026-08-30T10:01:00.000Z"),
        _line("user", "Also add a regression test for the empty-input case"),
        _line("assistant", "Added the streaming regression test and it passes.",
              timestamp="2026-08-30T11:22:33.000Z"),
    ])
    learn_from_transcript(session, path, project=str(tmp_path))
    ep = session.query(Episode).one()
    assert ep.occurred_at.year == 2026
    assert ep.occurred_at.month == 8
    assert ep.occurred_at.day == 30
    assert ep.occurred_at.hour == 11


def test_a_trivial_session_is_not_an_episode(session, tmp_path):
    """`memee --help` is not an event worth a row in a life's timeline."""
    from memee.storage.models import Episode

    path = _write_transcript(tmp_path, [
        _line("user", "what does memee status do?"),
        _line("assistant", "It prints the terminal dashboard."),
        _line("user", "ok"),
    ])
    report = learn_from_transcript(session, path, project=str(tmp_path))
    assert report["episodes"] == 0
    assert session.query(Episode).count() == 0


def test_the_hook_rerunning_does_not_duplicate_the_episode(
    session, transcript, tmp_path
):
    """SessionEnd can fire twice on the same transcript. One episode, still."""
    from memee.storage.models import Episode

    learn_from_transcript(session, transcript, project=str(tmp_path))
    second = learn_from_transcript(session, transcript, project=str(tmp_path))
    assert second["episodes"] == 0
    assert session.query(Episode).count() == 1


def test_a_work_session_lands_in_the_project_realm_and_is_visible(session, tmp_path):
    """An ordinary coding session is "what they're on now" — project realm — so
    the persona's now/voice sections (which read professional+project by
    default) actually see it. The personal-defaulting episode classifier hid
    every auto-minted work session; a positive personal signal still wins."""
    from memee.engine.episodes import timeline
    from memee.storage.models import Episode

    path = _write_transcript(tmp_path, [
        _line("user", "Refactor the invoice export so the CSV writer streams "
                      "rows instead of buffering everything in memory",
              sessionId="sess-work"),
        _line("assistant", "Done — the export now streams row by row and the "
                           "memory ceiling test passes."),
        _line("user", "Also make sure the header row is only written once per file"),
        _line("assistant", "Header is written once; added a regression test for "
                           "the double-header bug."),
    ])
    learn_from_transcript(session, path, project=str(tmp_path))

    ep = session.query(Episode).one()
    assert ep.realm == "project", ep.realm
    # Visible on a default (personal-withheld) read.
    assert any(e.id == ep.id for e in timeline(session))


def test_a_personal_session_lands_in_the_personal_realm(session, tmp_path):
    from memee.storage.models import Episode

    path = _write_transcript(tmp_path, [
        _line("user", "Help me plan my wife's birthday party for Saturday",
              sessionId="sess-personal"),
        _line("assistant", "Here is a plan for the birthday party at home."),
        _line("user", "My daughter is allergic to nuts, so keep the cake plain"),
        _line("assistant",
              "Understood — I picked a nut-free bakery near your home address "
              "and drafted the invitation for the family dinner on Saturday."),
    ])
    learn_from_transcript(session, path, project=str(tmp_path))
    ep = session.query(Episode).one()
    assert ep.realm == "personal"


def test_identity_document_content_is_never_stored_as_an_episode(
    session, tmp_path
):
    """The hard blocklist outranks the timeline; the hook still exits clean."""
    from memee.storage.models import Episode

    path = _write_transcript(tmp_path, [
        _line("user", "Fill in the visa form: my social security number is "
                      "123-45-6789 and the passport number is X1234567",
              sessionId="sess-blocked"),
        _line("assistant", "I filled in the identity section of the form."),
        _line("user", "Now double-check the dates on the second page please"),
        _line("assistant", "Checked; the travel dates on page two are consistent."),
    ])
    report = learn_from_transcript(session, path, project=str(tmp_path))
    assert report["episodes"] == 0
    assert session.query(Episode).count() == 0


def test_harness_output_never_becomes_the_episode_title(session, tmp_path):
    from memee.storage.models import Episode

    path = _write_transcript(tmp_path, [
        _line("user", "<task-notification><summary>subagent finished the "
                      "refactor of the uploader module</summary>"
                      "</task-notification>", sessionId="sess-harness"),
        _line("user", "Now wire the uploader retry into the queue drain path"),
        _line("assistant", "Wired the retry into the drain path in queue.py."),
        _line("user", "Also make the backoff exponential rather than linear"),
        _line("assistant", "Backoff is exponential now and the tests are green."),
    ])
    learn_from_transcript(session, path, project=str(tmp_path))
    ep = session.query(Episode).one()
    assert "task-notification" not in ep.title
    assert "subagent finished" not in ep.title
    assert ep.title.startswith("Now wire the uploader retry")


def test_auto_episodes_can_be_switched_off(session, transcript, monkeypatch):
    from memee.storage.models import Episode

    monkeypatch.setenv("MEMEE_AUTO_EPISODES", "0")
    report = learn_from_transcript(session, transcript)
    assert report["episodes"] == 0
    assert session.query(Episode).count() == 0
    # …and the memories are still mined: the switch is episode-only.
    assert report["recorded"] + report["staged"] == 2


def test_the_stdin_hook_mints_an_episode_and_prints_nothing_to_stdout(
    tmp_path, monkeypatch, transcript
):
    """SessionEnd's contract: exit 0, stdout empty — even now it writes more."""
    db_path = _patch_db(tmp_path, monkeypatch)
    payload = json.dumps({
        "session_id": "sess-from-hook",
        "transcript_path": transcript,
        "cwd": str(tmp_path),
    })
    result = CliRunner().invoke(
        cli, ["learn", "--transcript-stdin"], input=payload
    )
    assert result.exit_code == 0
    # stdout is what Claude Code renders back into the conversation; the
    # write-back receipt is operator business and goes to stderr.
    assert result.stdout == ""
    assert "1 episode" in result.stderr

    from memee.storage.database import get_engine, get_session, init_db
    from memee.storage.models import Episode

    db = get_session(init_db(get_engine(db_path)))
    try:
        assert db.query(Episode).count() == 1
    finally:
        db.close()


# ── post_task_review minting ────────────────────────────────────────────


FIX_DIFF = """diff --git a/uploader.py b/uploader.py
--- a/uploader.py
+++ b/uploader.py
@@ -10,0 +11,3 @@
+    if payload is None:
+        raise ValueError("refusing to upload an empty payload")
+    backoff = min(2 ** attempt, 30)
"""


def _seeded_pattern(session):
    """A validated pattern whose keyword appears in a diff hunk."""
    from memee.engine.tag_index import sync_memory_tags
    from memee.storage.models import MaturityLevel, MemoryType

    memory = Memory(
        type=MemoryType.PATTERN.value,
        title="Always set an explicit timeout on outbound HTTP calls",
        content="Requests without a timeout hang the worker forever. "
                "Pass timeout= on every call.",
        tags=["python", "http", "timeout"],
        maturity=MaturityLevel.VALIDATED.value,
        confidence_score=0.8,
    )
    session.add(memory)
    session.flush()
    sync_memory_tags(session, memory)
    session.commit()
    return memory


def test_unmatched_hunk_of_a_fix_commit_is_minted(session, monkeypatch):
    from memee.engine.feedback import post_task_review

    off = post_task_review(session, FIX_DIFF, commit_message="fix: uploader crashed")
    assert off["new_patterns"] == 0  # git already has the commit
    monkeypatch.setenv("MEMEE_MINT_FIX_COMMITS", "1")
    result = post_task_review(
        session, FIX_DIFF,
        commit_message="fix: uploader crashed on an empty payload",
    )
    assert result["new_patterns"] == 1
    minted = [m for m in result["minted"] if m["status"] == "recorded"]
    assert minted and minted[0]["heuristic"] == "fix-commit"

    memory = session.query(Memory).filter(Memory.type == "lesson").one()
    assert "uploader.py" in memory.title
    assert "python" in memory.tags
    assert memory.source_type == "llm"


def test_a_non_fix_commit_message_mints_nothing(session):
    from memee.engine.feedback import post_task_review

    result = post_task_review(
        session, FIX_DIFF, commit_message="feat: add exponential backoff"
    )
    assert result["new_patterns"] == 0
    assert result["minted"] == []
    assert session.query(Memory).count() == 0


def test_no_commit_message_leaves_the_old_behaviour_untouched(session):
    from memee.engine.feedback import post_task_review

    result = post_task_review(session, FIX_DIFF)
    assert result["new_patterns"] == 0
    assert session.query(Memory).count() == 0


def test_a_matched_hunk_validates_and_is_not_re_learned(session):
    """The old path still runs: a matched pattern is validated, not minted."""
    from memee.engine.feedback import post_task_review
    from memee.storage.models import MemoryValidation

    pattern = _seeded_pattern(session)
    matched_diff = (
        "diff --git a/client.py b/client.py\n"
        "--- a/client.py\n"
        "+++ b/client.py\n"
        "@@ -1,0 +2,2 @@\n"
        "+    resp = requests.post(url, json=body, timeout=10)\n"
        "+    resp.raise_for_status()\n"
    )
    result = post_task_review(
        session, matched_diff,
        commit_message="fix: client hung on a slow endpoint",
    )

    assert result["patterns_followed"] >= 1
    assert session.query(MemoryValidation).filter_by(
        memory_id=pattern.id
    ).count() == 1
    # Nothing new: the hunk was explained by the pattern it matched.
    assert session.query(Memory).filter(Memory.type == "lesson").count() == 0


def test_unmatched_hunks_skips_hunks_that_matched_a_keyword():
    from memee.engine.feedback import split_hunks, unmatched_hunks

    assert len(split_hunks(FIX_DIFF)) == 1
    assert unmatched_hunks(FIX_DIFF, ["timeout"]) != []
    assert unmatched_hunks(FIX_DIFF, ["backoff"]) == []


def test_minting_never_breaks_the_review_it_rides_on(session, monkeypatch):
    """A minting failure must not lose the impact work already committed."""
    import memee.engine.feedback as fb

    def boom(*a, **kw):
        raise RuntimeError("gate exploded")

    monkeypatch.setattr(fb, "mint_from_diff", boom)
    result = fb.post_task_review(
        session, FIX_DIFF, commit_message="fix: something"
    )
    assert result["new_patterns"] == 0


# ── SessionEnd hook installation ────────────────────────────────────────


def test_session_end_hook_is_part_of_the_installed_set():
    from memee.hooks_config import MEMEE_MARK, memee_hook_definitions

    defs = memee_hook_definitions()
    assert "SessionEnd" in defs
    entry = defs["SessionEnd"][0]
    # The executable is resolved to an absolute path off-PATH (so /bin/sh finds
    # it); assert on the basename + subcommand, not the literal.
    import os
    import shlex

    parts = shlex.split(entry["command"])
    assert os.path.basename(parts[0]).replace(".exe", "") == "memee"
    assert parts[1:] == ["learn", "--transcript-stdin"]
    assert entry[MEMEE_MARK] is True


def test_installing_session_end_preserves_foreign_settings(tmp_path):
    from memee.hooks_config import install_hooks_for_tool, read_settings

    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "model": "opus",
        "hooks": {
            "SessionEnd": [
                {"matcher": "", "hooks": [
                    {"type": "command", "command": "my-own-cleanup.sh"},
                ]},
            ],
        },
    }))

    install_hooks_for_tool(path, backup=False)
    cfg, _ = read_settings(path)

    assert cfg["model"] == "opus"
    commands = [
        entry["command"]
        for block in cfg["hooks"]["SessionEnd"]
        for entry in block["hooks"]
    ]
    from memee.hooks_config import memee_hook_definitions

    memee_cmd = memee_hook_definitions()["SessionEnd"][0]["command"]
    assert "my-own-cleanup.sh" in commands
    assert memee_cmd in commands


def test_session_end_installation_is_idempotent(tmp_path):
    from memee.hooks_config import install_hooks_for_tool, read_settings

    path = tmp_path / "settings.json"
    for _ in range(3):
        install_hooks_for_tool(path, backup=False)

    cfg, _ = read_settings(path)
    commands = [
        entry["command"]
        for block in cfg["hooks"]["SessionEnd"]
        for entry in block["hooks"]
    ]
    from memee.hooks_config import memee_hook_definitions

    assert commands == [memee_hook_definitions()["SessionEnd"][0]["command"]]


def test_uninstall_removes_the_session_end_hook_too(tmp_path):
    from memee.hooks_config import (
        install_hooks_for_tool,
        read_settings,
        uninstall_hooks_for_tool,
    )

    path = tmp_path / "settings.json"
    install_hooks_for_tool(path, backup=False)
    uninstall_hooks_for_tool(path, backup=False)

    cfg, _ = read_settings(path)
    assert "hooks" not in cfg


def test_cited_memory_gets_implicit_acceptance(session, tmp_path):
    """A memory the agent CITES `[mem:xxxx]` in its output is confirmed used —
    the automatic flywheel signal, no search_feedback call required."""
    from memee.engine.citations import cite_token
    from memee.engine.transcript import learn_from_transcript
    from memee.storage.models import MaturityLevel, Memory, MemoryType

    mem = Memory(
        type=MemoryType.PATTERN.value,
        title="Always set a timeout on outbound HTTP",
        content="A hung dependency otherwise exhausts the pool.",
        tags=["http"], confidence_score=0.5,
        maturity=MaturityLevel.HYPOTHESIS.value,
    )
    session.add(mem)
    session.commit()
    before = mem.confidence_score
    token = cite_token(mem.id)          # [mem:xxxxxxxx]

    path = _write_transcript(tmp_path, [
        _line("user", "wire up the uploader", cwd=str(tmp_path)),
        _line("assistant", [
            {"type": "text",
             "text": f"Set timeout=10 per {token} to avoid a hung worker."},
        ]),
    ])
    report = learn_from_transcript(session, path)

    assert report["cited"] == 1
    session.expire_all()
    after = session.get(Memory, mem.id)
    assert after.confidence_score > before           # soft-validated by the cite
    assert (after.application_count or 0) >= 1        # counted as applied


def test_uncited_memory_is_untouched(session, tmp_path):
    from memee.engine.transcript import learn_from_transcript
    from memee.storage.models import MaturityLevel, Memory, MemoryType

    mem = Memory(
        type=MemoryType.PATTERN.value, title="Never log secrets in plaintext",
        content="Redact tokens before they reach the log sink.",
        tags=["security"], confidence_score=0.5,
        maturity=MaturityLevel.HYPOTHESIS.value,
    )
    session.add(mem)
    session.commit()
    before = mem.confidence_score

    path = _write_transcript(tmp_path, [
        _line("user", "add logging to the worker", cwd=str(tmp_path)),
        _line("assistant", [{"type": "text", "text": "Added a logger to worker.py."}]),
    ])
    report = learn_from_transcript(session, path)

    assert report["cited"] == 0
    session.expire_all()
    assert session.get(Memory, mem.id).confidence_score == before


def test_remember_this_captures_the_prior_analysis(tmp_path):
    """"remember this" points at what the AGENT just produced, not the two
    words after the marker — so the analysis itself is saved."""
    from memee.engine.transcript import extract_candidates, parse_transcript

    analysis = ("The ATL budget should be about 25 percent of total spend; the "
                "Christmas chapter is best as a 20s adaptation of the hero master.")
    path = _write_transcript(tmp_path, [
        _line("user", "analyze the ATL budget", cwd=str(tmp_path)),
        _line("assistant", [{"type": "text", "text": analysis}]),
        _line("user", "great, remember this analysis"),
    ])
    cands = [c for c in extract_candidates(parse_transcript(path)) if c.kind == "memory"]
    assert len(cands) == 1
    assert cands[0].heuristic == "marker"
    assert "ATL budget" in cands[0].content        # the analysis, not "analysis"
    assert "25 percent" in cands[0].content


def test_remember_with_inline_content_still_saves_that(tmp_path):
    """When the user supplies the content after the marker, that's what's kept
    (not the prior turn)."""
    from memee.engine.transcript import extract_candidates, parse_transcript

    path = _write_transcript(tmp_path, [
        _line("assistant", [{"type": "text", "text": "ok"}]),
        _line("user", "remember this: always brief the PR agency two weeks "
                      "before a launch or the campaign leaks"),
    ])
    cands = [c for c in extract_candidates(parse_transcript(path)) if c.kind == "memory"]
    assert len(cands) == 1
    assert "PR agency two weeks" in cands[0].content


def test_short_single_sentence_marker_is_saved(session, tmp_path):
    """An explicit 'remember this: <one short rule>' must not be dropped just
    because the rule has no internal punctuation (title == content). The
    strongest save signal — the user said so — always records."""
    from memee.engine.transcript import learn_from_transcript

    path = _write_transcript(tmp_path, [
        _line("user", "remember this: always pin dependency versions to avoid drift"),
    ])
    report = learn_from_transcript(session, path)
    assert report["recorded"] == 1
    m = session.query(Memory).one()
    assert "pin dependency versions" in m.content
    assert m.title.strip().lower() != m.content.strip().lower()


@pytest.mark.parametrize("phrase", [
    "remember that", "save this", "keep this", "ulož si to", "poznamenej si",
])
def test_marker_vocabulary_variants_capture_prior_analysis(session, tmp_path, phrase):
    """Common 'save it' phrasings all capture the agent's prior analysis, not
    just the canonical 'remember this'."""
    from memee.engine.transcript import extract_candidates, parse_transcript

    analysis = ("The retry backoff should be exponential with jitter capped at "
                "30 seconds to avoid a thundering herd on the queue.")
    path = _write_transcript(tmp_path, [
        _line("assistant", [{"type": "text", "text": analysis}]),
        _line("user", phrase),
    ])
    cands = [c for c in extract_candidates(parse_transcript(path))
             if c.kind == "memory"]
    assert len(cands) == 1
    assert "retry backoff" in cands[0].content


# ── Auto-episode privacy hardening (adversarial audit, 2026-09-02) ────────


def _episode_transcript(tmp_path, middle: str, *, session_id: str = "sess-ep-1"):
    """A minable session: neutral opening and closing, ``middle`` in between."""
    return _write_transcript(tmp_path, [
        _line("user", "Please add a retry loop to the uploader module and "
                      "keep the test suite green.", sessionId=session_id),
        _line("assistant", [{"type": "text", "text":
              "Added a retry loop around requests.post in uploader.py and "
              "updated the unit tests."}]),
        _line("user", middle),
        _line("assistant", [{"type": "text", "text":
              "Noted. I will keep that in mind while finishing the retry "
              "work in the uploader."}]),
        _line("user", "Now run the linter over the module and report back."),
        _line("assistant", [{"type": "text", "text":
              "The retry loop is in place, ruff is clean and the suite "
              "passes."}]),
    ])


PERSONAL_MIDDLE = (
    "Also my wife and kids booked the family holiday for the first week of "
    "August, so I am offline then — and my mother's hospital appointment is "
    "the Tuesday after, which I need to drive her to. Remind me to move the "
    "standup and to tell the client we are away, because the last time this "
    "came up I forgot and it was awkward for everyone involved."
)


def test_episode_realm_reads_the_middle_of_the_session(session, tmp_path):
    """HIGH-1: personal content in the MIDDLE now decides the realm."""
    from memee.engine.episodes import classify_event_realm, timeline
    from memee.storage.models import Episode

    path = _episode_transcript(tmp_path, PERSONAL_MIDDLE)
    report = learn_from_transcript(session, path, project=str(tmp_path),
                                   session_id="sess-ep-1")
    assert report["episodes"] == 1

    episode = session.query(Episode).one()
    # The old inputs — title + summary — carry no personal signal at all,
    # which is exactly why the bug was invisible.
    assert classify_event_realm(
        f"{episode.title}\n{episode.summary or ''}"
    ) == "project"
    assert episode.realm == "personal"
    # …so it is withheld from the default cross-agent timeline.
    assert timeline(session) == []
    assert [e.id for e in timeline(session, include_personal=True)] == [episode.id]


def test_a_plain_work_session_is_still_a_project_episode(session, tmp_path):
    from memee.engine.episodes import timeline
    from memee.storage.models import Episode

    path = _episode_transcript(
        tmp_path,
        "Also please make the backoff exponential rather than linear, and add "
        "a regression test for the queue drain path while you are in there.",
    )
    learn_from_transcript(session, path, project=str(tmp_path),
                          session_id="sess-ep-work")
    episode = session.query(Episode).one()
    assert episode.realm == "project"
    assert [e.id for e in timeline(session)] == [episode.id]


# ── Idempotency (MEDIUM-4) ───────────────────────────────────────────────


def test_re_mining_is_idempotent_past_the_lookback_window(session, tmp_path):
    """MEDIUM-4: the bounded 200-row scan stopped protecting after 200 rows."""
    from memee.engine.episodes import record_episode
    from memee.engine.transcript import _EPISODE_LOOKBACK
    from memee.storage.models import Episode

    path = _episode_transcript(tmp_path, "Also bump the retry ceiling to five "
                                         "attempts before we give up.",
                               session_id="sess-dupe")
    learn_from_transcript(session, path, project=str(tmp_path),
                          session_id="sess-dupe")
    assert session.query(Episode).count() == 1

    # Bury it under more than the lookback window's worth of newer episodes.
    for i in range(_EPISODE_LOOKBACK + 5):
        record_episode(session, f"Unrelated event number {i}",
                       realm="professional", commit=False)
    session.commit()
    buried = session.query(Episode).count()
    assert buried == _EPISODE_LOOKBACK + 6

    report = learn_from_transcript(session, path, project=str(tmp_path),
                                   session_id="sess-dupe")
    assert report["episodes"] == 0
    assert session.query(Episode).count() == buried


def test_the_idempotency_marker_survives_like_metacharacters(session, tmp_path):
    """A transcript path is the marker when no session id is declared."""
    from memee.storage.models import Episode

    weird = tmp_path / "a_b%c"
    weird.mkdir()
    path = _episode_transcript(weird, "Also add the drain test.", session_id="")
    for _ in range(2):
        learn_from_transcript(session, path, project=str(weird))
    assert session.query(Episode).count() == 1


# ── Titles (MEDIUM-5) ────────────────────────────────────────────────────


@pytest.mark.parametrize("junk", [
    "\U0001f389" * 22,               # emoji only — no word character
    "-" * 25,                        # punctuation only
    "12345678901234567890",          # digits only: \w, but not a word
    "..... ::::: +++++ #####",       # symbols only
    "____ ____ ____ ____ ____",      # underscores are \w and still not words
])
def test_a_title_with_no_word_is_not_an_episode_title(junk):
    from memee.engine.transcript import _usable_episode_title

    assert _usable_episode_title(junk) is False


@pytest.mark.parametrize("good", [
    "Add a retry loop to the uploader",
    "Přidej timeout do uploaderu",
    "Fix issue 4831 in the queue drain",
])
def test_a_real_title_is_still_usable(good):
    from memee.engine.transcript import _usable_episode_title

    assert _usable_episode_title(good) is True


@pytest.mark.parametrize("junk", ["\U0001f389" * 22, "1234567890 9876543210"])
def test_a_junk_first_turn_gives_the_title_to_the_next_message(session, tmp_path, junk):
    from memee.storage.models import Episode

    path = _write_transcript(tmp_path, [
        _line("user", junk, sessionId="sess-junk"),
        _line("assistant", [{"type": "text", "text":
              "I am not sure what that means — could you say what you want "
              "changed in the uploader module?"}]),
        _line("user", "Sorry, add the retry loop to the uploader please."),
        _line("assistant", [{"type": "text", "text":
              "Done: the retry loop is in place and the suite passes."}]),
    ])
    learn_from_transcript(session, path, project=str(tmp_path),
                          session_id="sess-junk")
    episode = session.query(Episode).one()
    assert episode.title == "Sorry, add the retry loop to the uploader please"


# ── Refusals are visible (MEDIUM-7b) ─────────────────────────────────────


class _Capture(logging.Handler):
    """Records emitted on one logger. ``caplog`` does not work in this module."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


def test_a_refused_episode_is_warned_about_and_counted(session, tmp_path):
    """MEDIUM-7b: at INFO on the root logger this was invisible everywhere.

    A refused episode (hard blocklist, realm policy) used to leave no trace:
    ``logger.info`` never reaches the default root level, and
    ``~/.memee/learn.log`` only ever sees ``format_learn_report``. So a
    session dropped by a false-positive secret match was silent twice over.
    """
    from memee.engine.transcript import format_learn_report
    from memee.storage.models import Episode

    # A hard-blocked title is the realistic refusal: record_episode raises and
    # the whole episode is dropped.
    path = _write_transcript(tmp_path, [
        _line("user", "Rotate DB_PASSWORD=hunter2secretvalue on staging today",
              sessionId="sess-blocked"),
        _line("assistant", [{"type": "text", "text":
              "Rotated the staging database credential and restarted the "
              "workers so they pick it up."}]),
        _line("user", "Good, now confirm the workers reconnected cleanly."),
        _line("assistant", [{"type": "text", "text":
              "All four workers reconnected and the queue is draining."}]),
    ])

    logger = logging.getLogger("memee.engine.transcript")
    capture = _Capture()
    logger.addHandler(capture)
    try:
        report = learn_from_transcript(session, path, project=str(tmp_path),
                                       session_id="sess-blocked")
    finally:
        logger.removeHandler(capture)

    assert session.query(Episode).count() == 0
    assert report["episodes"] == 0
    assert report["episodes_refused"] == 1
    warnings = [
        r.getMessage() for r in capture.records if r.levelno >= logging.WARNING
    ]
    assert any(
        "session episode" in m and "hard_blocked" in m for m in warnings
    ), warnings
    # …and the one line that reaches ~/.memee/learn.log says so.
    assert "1 episode refused" in format_learn_report(report)


def test_running_migrations_does_not_disable_memee_loggers(session):
    """The other half of MEDIUM-7b, and the reason it was invisible.

    ``init_db()`` runs Alembic in-process, and ``alembic/env.py`` called
    ``fileConfig`` with its default ``disable_existing_loggers=True`` — which
    switched off every ``memee.*`` logger created at import time. A
    ``logger.warning`` after the first migration check emitted nothing at all.
    """
    import memee.engine.transcript as _transcript

    assert _transcript.logger.disabled is False


# ── Non-regular transcript paths (LOW) ───────────────────────────────────


def test_a_fifo_transcript_path_is_refused_not_read(tmp_path):
    """LOW: opening a FIFO blocks forever — a hung SessionEnd hook."""
    import os
    import threading

    fifo = tmp_path / "pipe.jsonl"
    os.mkfifo(fifo)

    result = {}

    def _read():
        result["turns"] = parse_transcript(fifo)

    thread = threading.Thread(target=_read, daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive(), "parse_transcript blocked on a FIFO"
    assert result["turns"] == []



def test_opening_instruction_is_not_a_correction():
    """A session's FIRST user turn cannot be a correction — nothing preceded
    it. Seen live: a two-turn smoke test ("Řekni jen: ahoj z telefonu. Nic
    nedělej." → "Not logged in") became an anti-pattern in the real brain."""
    from memee.engine.transcript import Turn, extract_candidates

    turns = [
        Turn(role="user", text="Řekni jen: ahoj z telefonu. Nic nedělej."),
        Turn(role="assistant", text="Not logged in · Please run /login"),
    ]
    assert extract_candidates(turns) == []

    # The same words AFTER an assistant turn are a genuine correction.
    turns = [
        Turn(role="user", text="Nastav prosím ten server."),
        Turn(role="assistant", text="Spouštím server s výchozím portem 8080."),
        Turn(role="user", text="Ne, nikdy nespouštěj server na portu 8080, používej 7877."),
        Turn(role="assistant", text="Rozumím, používám port 7877."),
    ]
    assert [c.heuristic for c in extract_candidates(turns)] == ["correction"]
