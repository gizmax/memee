"""``memee adoption``: proven use is not the same number as blanket credit.

Audit 2026-11-14: "used" counted every ``validate`` / ``validate_implicit``
row. Over 30 days that was 229 blanket outcome credits (the briefing showed a
memory, the task went well) plus 255 ``validate`` rows of which 209 were
signed ``import:*`` — citations of imported memories whose actor had fallen
back to the memory's own provenance. Tool-grounded transcript use was logged as
``validate_implicit`` too, so it could not be told from the blanket credit.

The fix, without a schema migration: two new audit verbs (``validate_cited``,
``usage_grounded``) for proven use, ``validate_implicit`` kept for the blanket
credit only, ``import:*`` actors excluded from the metric, and every
"already credited?" guard reading the full verb set so nothing is credited
twice.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from memee.engine import interview as iv
from memee.engine.citations import confirm_citation, short_hash
from memee.engine.layer_stats import layer_usage, usage_totals
from memee.engine.outcome import learn_from_outcome
from memee.engine.telemetry import BRIEFING_MARKER, record_briefing_event
from memee.engine.transcript import learn_from_transcript
from memee.storage.audit import (
    ACTION_USAGE_GROUNDED,
    ACTION_VALIDATE,
    ACTION_VALIDATE_CITED,
    ACTION_VALIDATE_IMPLICIT,
    log_event,
)
from memee.storage.models import (
    AuditEvent,
    MaturityLevel,
    Memory,
    MemoryType,
    SearchEvent,
    SearchRankingSnapshot,
    utcnow,
)

SID = "sess-split-1"


@pytest.fixture(autouse=True)
def _learning_env(monkeypatch):
    monkeypatch.setenv("MEMEE_TELEMETRY", "1")
    monkeypatch.setenv("MEMEE_USAGE_LEARNING", "1")
    monkeypatch.setenv("MEMEE_OUTCOME_LEARNING", "1")
    for name in ("MEMEE_AGENT", "MEMEE_SESSION_ID", "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)


def _mem(session, title, **kw) -> Memory:
    m = Memory(
        type=MemoryType.PATTERN.value,
        title=title,
        content=f"{title} — body long enough to be real content for the gate.",
        tags=["python"],
        confidence_score=0.5,
        maturity=MaturityLevel.HYPOTHESIS.value,
        **kw,
    )
    session.add(m)
    session.commit()
    return m


def _three(session):
    return [
        _mem(session, "Use timeout on outbound API calls"),
        _mem(session, "Enable SQLite WAL mode for the reporting DB"),
        _mem(session, "Prefer selectinload over lazy loading in hot paths"),
    ]


def _brief(session, mems, sid=SID):
    text = "\n".join(
        f"  ✓ [mem:{short_hash(m.id)} · hypothesis 50%] {m.title}" for m in mems
    )
    eid = record_briefing_event(
        session, "write the uploader", len(mems),
        shown_memory_ids=[m.id for m in mems], briefing_text=text,
        session_id=sid,
    )
    assert eid is not None
    return eid


def _stop(session, sid=SID):
    return learn_from_outcome(
        session, session_id=sid, success=True, patterns_followed=1,
    )


def _window():
    return utcnow() - timedelta(days=1)


def _actions(session, mid):
    return [a for (a,) in session.query(AuditEvent.action).filter(
        AuditEvent.memory_id == mid)]


# ── the acceptance scenario ──────────────────────────────────────────────


def test_brief_three_cite_one_stop_gives_proven_1_credited_2(session):
    a, b, c = _three(session)
    _brief(session, [a, b, c])
    confirm_citation(session, a, actor_session=SID)
    receipt = _stop(session)

    assert receipt["learned"] == 2                    # the cited one is excluded
    assert set(receipt["memories"]) == {b.id, c.id}
    assert _actions(session, a.id) == [ACTION_VALIDATE_CITED]

    d = layer_usage(session, _window())["layers"]["L1"]
    assert (d["shown"], d["proven"], d["credited"]) == (3, 1, 2)

    t = usage_totals(session, _window())
    assert (t["proven"], t["credited"]) == (1, 2)
    assert t["by_kind"]["cited"] == 1


def test_second_stop_does_not_double_the_credit(session):
    a, b, c = _three(session)
    _brief(session, [a, b, c])
    confirm_citation(session, a, actor_session=SID)
    _stop(session)
    second = _stop(session)
    assert second["learned"] == 0

    # Even a fresh briefing in the same conversation: once per memory per
    # session, whichever verb the first credit was logged under.
    _brief(session, [a, b, c])
    third = _stop(session)
    assert third["learned"] == 0

    t = usage_totals(session, _window())
    assert (t["proven"], t["credited"]) == (1, 2)
    session.expire_all()
    assert session.get(Memory, b.id).application_count == 1


def test_import_validate_counts_nowhere(session):
    m = _mem(session, "Imported advice from an old chat export")
    _brief(session, [m])
    log_event(session, ACTION_VALIDATE, m, actor_agent="import:chatgpt",
              actor_session=SID, commit=True)

    d = layer_usage(session, _window())["layers"]["L1"]
    assert (d["proven"], d["credited"]) == (0, 0)
    t = usage_totals(session, _window())
    assert (t["proven"], t["credited"], t["ignored_import"]) == (0, 0, 1)


def test_legacy_validate_implicit_rows_read_as_credited(session):
    """Rows written before the split — including tool-grounded use, which was
    logged as ``validate_implicit`` — stay blanket credit, and still block a
    second credit in the same session."""
    m = _mem(session, "Retry uploads with exponential backoff and jitter")
    _brief(session, [m])
    log_event(session, ACTION_VALIDATE_IMPLICIT, m, actor_agent="outcome",
              actor_session=SID, commit=True)

    d = layer_usage(session, _window())["layers"]["L1"]
    assert (d["proven"], d["credited"]) == (0, 1)
    assert _stop(session)["learned"] == 0


def test_legacy_explicit_validate_by_an_agent_is_proven(session):
    m = _mem(session, "Pin the Postgres image to a minor version")
    _brief(session, [m])
    log_event(session, ACTION_VALIDATE, m, actor_agent="claude-code",
              actor_session=SID, commit=True)
    d = layer_usage(session, _window())["layers"]["L1"]
    assert (d["proven"], d["credited"]) == (1, 0)
    assert usage_totals(session, _window())["by_kind"]["explicit"] == 1


# ── writers: the right verb, the right actor ─────────────────────────────


def test_usage_verbs_never_borrow_the_memorys_provenance(session):
    """The root of the 209 ``import:*`` rows: with no explicit actor, a
    citation was signed with the memory's source_agent / source_session."""
    m = _mem(session, "Imported fact about the deploy pipeline",
             source_agent="import:chatgpt", source_session="decompose:9a46e57e")
    confirm_citation(session, m)
    log_event(session, ACTION_VALIDATE, m, commit=True)
    rows = session.query(AuditEvent).filter(AuditEvent.memory_id == m.id).all()
    assert {r.action for r in rows} == {ACTION_VALIDATE_CITED, ACTION_VALIDATE}
    for r in rows:
        assert not (r.actor_agent or "").startswith("import:")
        assert (r.actor_session or "") == ""


def _line(role, content):
    return json.dumps({"type": role, "message": {"role": role, "content": content}})


def _transcript(tmp_path, lines, name="s.jsonl"):
    p = tmp_path / name
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(p)


def _memory_get(tool_id, m):
    body = json.dumps({"status": "ok", "memory": {"id": m.id, "title": m.title}})
    return [
        _line("assistant", [{"type": "tool_use", "id": tool_id,
                             "name": "mcp__memee__memory_get",
                             "input": {"memory_id": short_hash(m.id)}}]),
        _line("user", [{"type": "tool_result", "tool_use_id": tool_id,
                        "content": [{"type": "text", "text": body}]}]),
    ]


def test_tool_grounded_use_is_logged_as_usage_grounded(session, tmp_path):
    m = _mem(session, "Retry uploads with exponential backoff and jitter")
    path = _transcript(tmp_path, [
        _line("user", "What's our retry policy for uploads?"),
        *_memory_get("toolu_1", m),
        _line("assistant", [{"type": "text", "text":
              "I'll retry uploads with exponential backoff and jitter."}]),
    ])
    report = learn_from_transcript(session, path, session_id=SID,
                                   agent="claude-code")
    assert report["usage_credited"] == 1
    rows = session.query(AuditEvent).filter(AuditEvent.memory_id == m.id).all()
    assert [r.action for r in rows] == [ACTION_USAGE_GROUNDED]
    assert rows[0].actor_agent == "claude-code"
    assert rows[0].actor_session == SID
    t = usage_totals(session, _window())
    assert (t["proven"], t["credited"], t["by_kind"]["grounded"]) == (1, 0, 1)


def test_tool_grounded_use_defers_to_an_earlier_outcome_credit(session, tmp_path):
    """The Stop hook already credited it this session (blanket): the transcript
    miner must not add a second usage bump on top."""
    m = _mem(session, "Retry uploads with exponential backoff and jitter")
    _brief(session, [m])
    assert _stop(session)["learned"] == 1
    path = _transcript(tmp_path, [
        _line("user", "What's our retry policy for uploads?"),
        *_memory_get("toolu_1", m),
        _line("assistant", [{"type": "text", "text":
              "I'll retry uploads with exponential backoff and jitter."}]),
    ])
    assert learn_from_transcript(session, path, session_id=SID)["usage_credited"] == 0
    session.expire_all()
    assert session.get(Memory, m.id).application_count == 1


def test_transcript_citation_mined_twice_is_confirmed_once(session, tmp_path):
    m = _mem(session, "Use a context manager for the subprocess handle")
    path = _transcript(tmp_path, [
        _line("user", "How do I manage the subprocess handle?"),
        _line("assistant", [{"type": "text", "text":
              f"Applying [mem:{short_hash(m.id)}] — wrap it."}]),
    ])
    first = learn_from_transcript(session, path, session_id=SID, agent="codex")
    second = learn_from_transcript(session, path, session_id=SID, agent="codex")
    assert (first["cited"], second["cited"]) == (1, 0)
    rows = session.query(AuditEvent).filter(
        AuditEvent.memory_id == m.id,
        AuditEvent.action == ACTION_VALIDATE_CITED).all()
    assert len(rows) == 1 and rows[0].actor_agent == "codex"
    session.expire_all()
    assert session.get(Memory, m.id).application_count == 1


# ── the forget rule still sees every kind of use ─────────────────────────


@pytest.mark.parametrize("action", [ACTION_VALIDATE_CITED, ACTION_USAGE_GROUNDED])
def test_new_usage_verbs_veto_the_forget_question(session, monkeypatch, action):
    for name in ("MEMEE_INTERVIEW", "MEMEE_INTERVIEW_MAX_PER_DAY", "MEMEE_QUIET",
                 "MEMEE_FORGET_WINDOW_DAYS", "MEMEE_FORGET_MIN_SHOWN"):
        monkeypatch.delenv(name, raising=False)
    m = _mem(session, "Use exponential backoff on the flaky uploader")
    when = utcnow() - timedelta(days=1)
    for i in range(6):
        ev = SearchEvent(query_text=f"task {i}", returned_count=1,
                         latency_ms=0.0, ranker_version=BRIEFING_MARKER,
                         created_at=when)
        session.add(ev)
        session.flush()
        session.add(SearchRankingSnapshot(event_id=ev.id, memory_id=m.id, rank=0))
    session.commit()
    q = iv.next_question(session)
    assert q is not None and q["kind"] == iv.KIND_FORGET   # baseline: asked
    log_event(session, action, m, actor_agent="claude-code", commit=True)
    assert iv._forget_candidate(session, set()) is None


# ── surfaces ─────────────────────────────────────────────────────────────


def test_adoption_cli_shows_proven_and_credited_separately(db_engine, monkeypatch):
    from click.testing import CliRunner

    from memee import cli as cli_mod
    from memee.storage import database
    from memee.storage.database import get_session

    monkeypatch.setattr(database, "init_db", lambda engine=None: db_engine)
    s = get_session(db_engine)
    a, b, c = _three(s)
    _brief(s, [a, b, c])
    confirm_citation(s, a, actor_agent="claude-code", actor_session=SID)
    _stop(s)
    log_event(s, ACTION_VALIDATE, c, actor_agent="import:chatgpt", commit=True)
    s.close()

    out = CliRunner().invoke(cli_mod.cli, ["adoption"])
    assert out.exit_code == 0, out.output
    assert "Proven use: 1 (cited 1" in out.output
    assert "Credited (blanket outcome credit, not proof of use): 2" in out.output
    assert "Ignored: 1 usage rows signed by import:* actors." in out.output
    row = next(ln for ln in out.output.splitlines() if "claude-code" in ln)
    assert row.split()[5] == "1"                      # the proven column

    out = CliRunner().invoke(cli_mod.cli, ["adoption", "--layers"])
    assert out.exit_code == 0, out.output
    assert "proven" in out.output and "credited" in out.output
    l1 = next(ln for ln in out.output.splitlines() if ln.strip().startswith("L1 "))
    # layer, what, shown, distinct, proven, use%, credited, tokens
    cols = l1.split()
    assert cols[2:7] == ["3", "3", "1", "33%", "2"]
