"""Always-on lines (Layer 0.6 context pointers, Layer 0.65 staging backlog)
appear once per session, plus at most one repeat carrying what changed.

Over 30 days the two were rendered 990 + 798 times (~29k tokens) with no
measurable use: the same pointers on every prompt of a conversation. With a
session id the hook brief now shows them on the first brief (SessionStart),
then once more only for a new pointer / a changed staging count, then never.
Without a session id nothing changes.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from memee import cli as cli_mod
from memee import config
from memee.engine import brief_trim
from memee.engine.context_store import write_context
from memee.storage.database import get_engine, get_session, init_db
from memee.storage.models import MaturityLevel, Memory, MemoryType



@pytest.fixture(autouse=True)
def _telemetry_on(monkeypatch):
    """These tests assert on recorded briefing events. Other test modules
    switch telemetry off process-wide at import (``os.environ.setdefault``),
    so pin it on here instead of inheriting whatever ran before."""
    monkeypatch.setenv("MEMEE_TELEMETRY", "1")

@pytest.fixture
def brain(tmp_path, monkeypatch):
    for var in ("MEMEE_QUIET", "MEMEE_SESSION", "CLAUDE_SESSION_ID", "MEMEE_AGENT",
                "MEMEE_BRIEF_ALWAYS_ON_ONCE"):
        monkeypatch.delenv(var, raising=False)
    db = tmp_path / "once.db"
    monkeypatch.setattr(config.settings, "db_path", db)
    monkeypatch.setenv("MEMEE_DB_PATH", str(db))
    # Isolate the once-per-session rule from the 30-minute bullet dedupe.
    monkeypatch.setenv("MEMEE_BRIEF_DEDUPE_MINUTES", "0")
    monkeypatch.setenv("MEMEE_BRIEF_HOOK_DEADLINE", "0")
    monkeypatch.setenv("MEMEE_RERANK", "0")
    engine = init_db(get_engine(db))
    s = get_session(engine)
    project = tmp_path / "proj"
    project.mkdir()
    yield {"session": s, "project": str(project.resolve())}
    s.close()


def _brief(brain, *, event="UserPromptSubmit", prompt=None, session_id="sess-once"):
    payload = {"hook_event_name": event, "cwd": brain["project"]}
    if session_id:
        payload["session_id"] = session_id
    if prompt is not None:
        payload["prompt"] = prompt
    res = CliRunner().invoke(
        cli_mod.cli,
        ["brief", "--project", brain["project"], "--format", "compact",
         "--budget", "400", "--fast"],
        input=json.dumps(payload),
    )
    assert res.exit_code == 0, res.output
    return res.output


def _ctx(brain, title):
    write_context(brain["session"], title, f"body of {title}", project=brain["project"])


def _stage(brain, n):
    for i in range(n):
        brain["session"].add(Memory(
            type=MemoryType.LESSON.value, title=f"Staged lesson number {i} waiting",
            content=f"Staged lesson body number {i} for review.", tags=["x"],
            maturity=MaturityLevel.HYPOTHESIS.value, status="staged",
        ))
    brain["session"].commit()


PROMPT = "postgres connection pooling timeout"


def test_context_pointer_once_then_only_what_is_new(brain):
    _ctx(brain, "Alpha migration halfway")
    first = _brief(brain, event="SessionStart")
    assert "Alpha migration halfway" in first

    # Every later prompt of the session: the pointer is not repeated.
    assert "Alpha migration halfway" not in _brief(brain, prompt=PROMPT)
    assert "Alpha migration halfway" not in _brief(brain, prompt=PROMPT)

    # A new pointer appears once — alone, the old one stays out.
    _ctx(brain, "Beta rollout parked")
    second = _brief(brain, prompt=PROMPT)
    assert "Beta rollout parked" in second
    assert "Alpha migration halfway" not in second

    # Shown twice already: a third change is not announced.
    _ctx(brain, "Gamma cleanup todo")
    third = _brief(brain, prompt=PROMPT)
    assert "Gamma cleanup todo" not in third and "Beta rollout parked" not in third


def test_staging_line_once_and_again_only_when_the_count_changes(brain):
    _stage(brain, 2)
    assert "2 lessons waiting in staging" in _brief(brain, event="SessionStart")
    # Same count on a second SessionStart (resume/compact) of the session.
    assert "waiting in staging" not in _brief(brain, event="SessionStart")
    _stage(brain, 1)
    again = _brief(brain, event="SessionStart")
    assert "3 lessons waiting in staging" in again
    _stage(brain, 1)
    assert "waiting in staging" not in _brief(brain, event="SessionStart")


def test_without_session_id_nothing_changes(brain):
    _ctx(brain, "Alpha migration halfway")
    _stage(brain, 2)
    for _ in range(3):
        out = _brief(brain, event="SessionStart", session_id="")
        assert "Alpha migration halfway" in out
        assert "2 lessons waiting in staging" in out
    for _ in range(2):
        assert "Alpha migration halfway" in _brief(brain, prompt=PROMPT, session_id="")


def test_kill_switch_restores_per_prompt_lines(brain, monkeypatch):
    monkeypatch.setenv(brief_trim.ONCE_ENV, "0")
    _ctx(brain, "Alpha migration halfway")
    _brief(brain, event="SessionStart")
    assert "Alpha migration halfway" in _brief(brain, prompt=PROMPT)


def test_sessions_are_independent(brain):
    _ctx(brain, "Alpha migration halfway")
    assert "Alpha migration halfway" in _brief(brain, event="SessionStart", session_id="a")
    assert "Alpha migration halfway" in _brief(brain, event="SessionStart", session_id="b")
    assert "Alpha migration halfway" not in _brief(brain, prompt=PROMPT, session_id="a")


# ── Pure function ──

RAW = """Open contexts:
  ○ Alpha — 2d [ctx:aaaa1111]
  ○ Beta — 1d [ctx:bbbb2222]

  ◇ 4 lessons waiting in staging — memee stage list
For "x":
  ✓ [mem:cccc3333 · tested 60%] Routed — body"""


def test_drop_once_rules():
    staging_fp = brief_trim.line_digest("4 lessons waiting in staging — memee stage list")
    assert brief_trim.drop_once_per_session(RAW, {}) == (RAW, 0)
    text, n = brief_trim.drop_once_per_session(RAW, {"L0.6": [{"aaaa1111"}]})
    assert "Alpha" not in text and "Beta" in text and "staging" in text and n == 1
    text, n = brief_trim.drop_once_per_session(
        RAW, {"L0.6": [{"aaaa1111"}, {"cccc0000"}], "L0.65": [{staging_fp}]})
    assert "Alpha" not in text and "Beta" not in text and "staging" not in text
    assert "Routed" in text and n == 3
    # A changed count is new once, never after two showings.
    text, _ = brief_trim.drop_once_per_session(RAW, {"L0.65": [{"tdeadbeef000"}]})
    assert "staging" in text
    text, _ = brief_trim.drop_once_per_session(RAW, {"L0.65": [{"t1"}, {"t2"}]})
    assert "staging" not in text
