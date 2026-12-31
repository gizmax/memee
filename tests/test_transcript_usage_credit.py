"""Tool-grounded usage credit — the second, behaviour-based evidence source.

``engine/outcome.py``'s implicit credit reads one signal: the briefing
SHOWED a memory and the task then went well. That signal never fires for a
pure Q&A session (no diff, no commit) and, per the 2026-09 audit, rarely
fired at all in production because corroboration was never wired from the
Stop hook (see ``tests/test_learn_auto.py``'s commit-detection tests).

This file covers the second source: a memory the transcript shows the agent
actually pulled up (``memory_get`` / ``get_briefing``) and THEN visibly
used — cited by hash or quoted by title — later in the same conversation.
Credited through the identical usage-only path implicit credit uses
(``outcome.credit_usage``: application_count / last_applied_at /
hypothesis→tested, never confidence) and the identical audit-based
once-per-memory-per-session dedupe, so it composes with the Stop-hook path
and with the pre-existing citation-confirm path without double-counting.
"""

from __future__ import annotations

import json

import pytest

from memee.engine.transcript import (
    credit_tool_grounded_usage,
    learn_from_transcript,
    parse_tool_events,
    parse_transcript,
)
from memee.storage.audit import ACTION_VALIDATE_IMPLICIT
from memee.storage.models import AuditEvent, MaturityLevel, Memory, MemoryType


@pytest.fixture(autouse=True)
def _learning_env(monkeypatch):
    monkeypatch.setenv("MEMEE_TELEMETRY", "1")
    monkeypatch.setenv("MEMEE_USAGE_LEARNING", "1")
    monkeypatch.setenv("MEMEE_OUTCOME_LEARNING", "1")


def _memory(session, title: str, **kw) -> Memory:
    m = Memory(
        type=kw.pop("type", MemoryType.PATTERN.value),
        title=title,
        content=f"{title} — body long enough to be real content for the gate.",
        tags=kw.pop("tags", ["python"]),
        confidence_score=kw.pop("confidence_score", 0.5),
        maturity=kw.pop("maturity", MaturityLevel.HYPOTHESIS.value),
        **kw,
    )
    session.add(m)
    session.commit()
    return m


def _line(role: str, content, **extra) -> str:
    payload = {"type": role, "message": {"role": role, "content": content}}
    payload.update(extra)
    return json.dumps(payload)


def _memory_get_call(tool_id: str, memory_id: str) -> str:
    return _line("assistant", [
        {"type": "tool_use", "id": tool_id, "name": "mcp__memee__memory_get",
         "input": {"memory_id": memory_id}},
    ])


def _memory_get_result(tool_id: str, memory) -> str:
    body = json.dumps({
        "status": "ok",
        "memory": {"id": memory.id, "title": memory.title},
    })
    return _line("user", [
        {"type": "tool_result", "tool_use_id": tool_id,
         "content": [{"type": "text", "text": body}]},
    ])


def _get_briefing_call(tool_id: str) -> str:
    return _line("assistant", [
        {"type": "tool_use", "id": tool_id, "name": "mcp__memee__get_briefing",
         "input": {"task": "write the uploader"}},
    ])


def _get_briefing_result(tool_id: str, memory) -> str:
    from memee.engine.citations import short_hash

    text = (
        f'For "write the uploader":\n'
        f"  ✓ [mem:{short_hash(memory.id)} · tested 60%] {memory.title}\n"
    )
    return _line("user", [
        {"type": "tool_result", "tool_use_id": tool_id,
         "content": [{"type": "text", "text": text}]},
    ])


def _assistant_text(text: str) -> str:
    return _line("assistant", [{"type": "text", "text": text}])


def _write(tmp_path, lines, name="session.jsonl") -> str:
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


# ── parse_tool_events ────────────────────────────────────────────────────


def test_parse_tool_events_pairs_call_and_result(tmp_path):
    path = _write(tmp_path, [
        _memory_get_call("toolu_1", "deadbeef"),
        _memory_get_result("toolu_1", type("M", (), {"id": "deadbeef-full", "title": "X"})()),
    ])
    events = parse_tool_events(path)
    assert len(events) == 1
    assert events[0].kind == "memory_get"
    assert "deadbeef-full" in events[0].result_text


def test_parse_tool_events_ignores_unrelated_tools(tmp_path):
    path = _write(tmp_path, [
        _line("assistant", [
            {"type": "tool_use", "id": "toolu_1", "name": "mcp__memee__memory_search",
             "input": {"query": "timeouts"}},
        ]),
        _line("user", [
            {"type": "tool_result", "tool_use_id": "toolu_1",
             "content": [{"type": "text", "text": "[]"}]},
        ]),
    ])
    assert parse_tool_events(path) == []


# ── credit_tool_grounded_usage: the happy paths ─────────────────────────


def test_citation_after_memory_get_is_confirmed_not_double_credited(session, tmp_path):
    """A literal ``[mem:xxxx]`` citation is already the STRONGER, pre-existing
    citation-confirm signal (``_confirm_transcript_citations`` →
    ``confirm_citation``, which also bumps confidence). The new tool-grounded
    usage path recognises the same citation but must defer to the citation
    that already ran, not add a second, redundant usage bump on top of it."""
    m = _memory(session, "Use a context manager for the subprocess handle")
    from memee.engine.citations import short_hash

    path = _write(tmp_path, [
        _line("user", "How do I manage the subprocess handle?"),
        _memory_get_call("toolu_1", short_hash(m.id)),
        _memory_get_result("toolu_1", m),
        _assistant_text(
            f"Applying [mem:{short_hash(m.id)}] — wrap it in a context manager."
        ),
    ])

    report = learn_from_transcript(session, path, session_id="sess-usage-1")
    assert report["cited"] == 1
    assert report["usage_credited"] == 0

    session.expire_all()
    got = session.get(Memory, m.id)
    assert got.application_count == 1           # confirm_citation's one bump — not two
    assert got.maturity == MaturityLevel.TESTED.value

    rows = (
        session.query(AuditEvent)
        .filter(AuditEvent.action == ACTION_VALIDATE_IMPLICIT, AuditEvent.memory_id == m.id)
        .all()
    )
    assert len(rows) == 0                        # no implicit-credit row was written


def test_title_quote_after_memory_get_is_credited_without_a_citation(session, tmp_path):
    """No ``[mem:]`` tag at all — the agent just visibly used what it looked up."""
    m = _memory(session, "Retry uploads with exponential backoff and jitter")
    from memee.engine.citations import short_hash

    path = _write(tmp_path, [
        _line("user", "What's our retry policy for uploads?"),
        _memory_get_call("toolu_1", short_hash(m.id)),
        _memory_get_result("toolu_1", m),
        _assistant_text(
            "I'll retry uploads with exponential backoff and jitter, capped at 5 tries."
        ),
    ])

    report = learn_from_transcript(session, path, session_id="sess-usage-2")
    assert report["usage_credited"] == 1
    session.expire_all()
    assert session.get(Memory, m.id).application_count == 1


def test_get_briefing_grounds_a_later_title_quote(session, tmp_path):
    """``get_briefing`` results carry titles, not a JSON id/title pair, so
    this is the shape most worth pinning: no literal ``[mem:]`` citation at
    all, just the agent visibly acting on what the briefing showed."""
    m = _memory(session, "Enable SQLite WAL mode for the reporting DB")

    path = _write(tmp_path, [
        _line("user", "Set up the reporting DB"),
        _get_briefing_call("toolu_1"),
        _get_briefing_result("toolu_1", m),
        _assistant_text("Done — applied: Enable SQLite WAL mode for the reporting DB."),
    ])

    report = learn_from_transcript(session, path, session_id="sess-usage-3")
    assert report["usage_credited"] == 1
    session.expire_all()
    assert session.get(Memory, m.id).application_count == 1


def test_get_briefing_citation_is_confirmed_not_double_credited(session, tmp_path):
    m = _memory(session, "Enable SQLite WAL mode for the reporting DB")
    from memee.engine.citations import short_hash

    path = _write(tmp_path, [
        _line("user", "Set up the reporting DB"),
        _get_briefing_call("toolu_1"),
        _get_briefing_result("toolu_1", m),
        _assistant_text(f"Done — [mem:{short_hash(m.id)}] enabled WAL mode."),
    ])

    report = learn_from_transcript(session, path, session_id="sess-usage-3b")
    assert report["cited"] == 1
    assert report["usage_credited"] == 0
    session.expire_all()
    assert session.get(Memory, m.id).application_count == 1


# ── conservativeness ──────────────────────────────────────────────────────


def test_citation_with_no_prior_tool_call_is_not_usage_credited(session, tmp_path):
    """The pre-existing citation-confirm path (soft-validate) still fires;
    this NEW usage-only path requires a real tool-call grounding and must
    stay silent without one."""
    m = _memory(session, "Use timeout on API calls")
    from memee.engine.citations import short_hash

    path = _write(tmp_path, [
        _line("user", "How should API calls handle timeouts?"),
        _assistant_text(f"Use [mem:{short_hash(m.id)}] — set a timeout."),
    ])

    report = learn_from_transcript(session, path, session_id="sess-usage-4")
    assert report["cited"] == 1              # the existing path still confirms it
    assert report["usage_credited"] == 0      # but not THIS path — no grounding
    session.expire_all()
    got = session.get(Memory, m.id)
    assert got.application_count == 1         # confirm_citation's one bump only


def test_short_title_quote_does_not_count(session, tmp_path):
    """A title under the quote floor is too generic to trust as a match."""
    m = _memory(session, "Use pooling")   # 11 chars, below _TITLE_QUOTE_MIN_CHARS
    from memee.engine.citations import short_hash

    path = _write(tmp_path, [
        _line("user", "Any DB advice?"),
        _memory_get_call("toolu_1", short_hash(m.id)),
        _memory_get_result("toolu_1", m),
        _assistant_text("Sure, let's use pooling for the connections."),
    ])

    report = learn_from_transcript(session, path, session_id="sess-usage-5")
    assert report["usage_credited"] == 0


def test_lookup_with_no_later_reference_is_not_credited(session, tmp_path):
    """Looking a memory up is not evidence on its own — it must be USED."""
    m = _memory(session, "Enable SQLite WAL mode for the reporting DB")
    from memee.engine.citations import short_hash

    path = _write(tmp_path, [
        _line("user", "What's the WAL guidance again?"),
        _memory_get_call("toolu_1", short_hash(m.id)),
        _memory_get_result("toolu_1", m),
        _assistant_text("Noted, thanks."),
    ])

    report = learn_from_transcript(session, path, session_id="sess-usage-6")
    assert report["usage_credited"] == 0
    session.expire_all()
    assert (session.get(Memory, m.id).application_count or 0) == 0


def test_reference_before_the_lookup_does_not_count(session, tmp_path):
    """Order matters: a citation BEFORE the tool call cannot be grounded by
    a lookup that hasn't happened yet."""
    m = _memory(session, "Use a context manager for the subprocess handle")
    from memee.engine.citations import short_hash

    path = _write(tmp_path, [
        _assistant_text(f"I recall [mem:{short_hash(m.id)}] from earlier."),
        _memory_get_call("toolu_1", short_hash(m.id)),
        _memory_get_result("toolu_1", m),
    ])

    report = learn_from_transcript(session, path, session_id="sess-usage-7")
    # The explicit citation still confirms via the pre-existing path...
    assert report["cited"] == 1
    # ...but the tool-grounded path finds no assistant turn AFTER the lookup.
    assert report["usage_credited"] == 0


# ── no double counting ────────────────────────────────────────────────────


def test_kill_switch_disables_usage_credit(session, tmp_path, monkeypatch):
    m = _memory(session, "Retry uploads with exponential backoff and jitter")
    from memee.engine.citations import short_hash

    path = _write(tmp_path, [
        _memory_get_call("toolu_1", short_hash(m.id)),
        _memory_get_result("toolu_1", m),
        _assistant_text(f"[mem:{short_hash(m.id)}] applied."),
    ])

    monkeypatch.setenv("MEMEE_OUTCOME_LEARNING", "0")
    report = learn_from_transcript(session, path, session_id="sess-usage-8")
    assert report["usage_credited"] == 0


def test_running_the_same_transcript_twice_does_not_double_credit(session, tmp_path):
    """Idempotency: a re-mine of the same session (catch-up, a retry) must
    not bump application_count a second time for the same memory."""
    m = _memory(session, "Retry uploads with exponential backoff and jitter")
    from memee.engine.citations import short_hash

    path = _write(tmp_path, [
        _memory_get_call("toolu_1", short_hash(m.id)),
        _memory_get_result("toolu_1", m),
        _assistant_text("I'll retry uploads with exponential backoff and jitter."),
    ])

    first = learn_from_transcript(session, path, session_id="sess-usage-9")
    assert first["usage_credited"] == 1
    session.expire_all()
    after_first = session.get(Memory, m.id).application_count

    second = learn_from_transcript(session, path, session_id="sess-usage-9")
    assert second["usage_credited"] == 0
    session.expire_all()
    assert session.get(Memory, m.id).application_count == after_first == 1


def test_stop_hook_credit_and_transcript_credit_do_not_double_count(session, tmp_path):
    """The two evidence sources — ``outcome.learn_from_outcome`` (Stop hook)
    and ``credit_tool_grounded_usage`` (SessionEnd) — share one audit trail,
    so a memory credited by one in this session is skipped by the other."""
    from memee.engine.outcome import OUTCOME_ACTOR, credit_usage
    from memee.storage.audit import log_event
    from datetime import datetime, timezone

    m = _memory(session, "Retry uploads with exponential backoff and jitter")
    from memee.engine.citations import short_hash

    # Simulate the Stop hook already having credited this memory this session.
    credit_usage(m, datetime.now(timezone.utc))
    log_event(session, ACTION_VALIDATE_IMPLICIT, m,
              actor_agent=OUTCOME_ACTOR, actor_session="sess-shared")
    session.commit()
    assert m.application_count == 1

    path = _write(tmp_path, [
        _memory_get_call("toolu_1", short_hash(m.id)),
        _memory_get_result("toolu_1", m),
        _assistant_text("I'll retry uploads with exponential backoff and jitter."),
    ])

    report = learn_from_transcript(session, path, session_id="sess-shared")
    assert report["usage_credited"] == 0
    session.expire_all()
    assert session.get(Memory, m.id).application_count == 1


# ── credit_tool_grounded_usage called directly ────────────────────────────


def test_credit_tool_grounded_usage_returns_receipt_shape(session, tmp_path):
    m = _memory(session, "Retry uploads with exponential backoff and jitter")
    from memee.engine.citations import short_hash

    path = _write(tmp_path, [
        _memory_get_call("toolu_1", short_hash(m.id)),
        _memory_get_result("toolu_1", m),
        _assistant_text("I'll retry uploads with exponential backoff and jitter."),
    ])
    turns = parse_transcript(path)
    receipt = credit_tool_grounded_usage(session, path, turns, session_id="sess-direct")
    assert receipt["credited"] == 1
    assert receipt["memories"] == [m.id]
    assert receipt["titles"] == [m.title]
