"""The UserPromptSubmit briefing routes on the prompt the harness sent.

Claude Code hands a UserPromptSubmit hook ``{"prompt", "session_id", …}`` on
stdin and exports no variable carrying the prompt. The installed hook used to
pass ``--task "$CLAUDE_USER_PROMPT"`` — a variable that never existed — so a
real brain logged 1457 of its 2844 briefings with an empty task, every one of
them showing the same unrelated bullet. ``brief`` now reads the prompt from
the payload, and the session id from that same payload (stdin drains once).
"""

from __future__ import annotations

import json

from click.testing import CliRunner

from memee import cli as cli_mod


def _capture(monkeypatch):
    seen: dict = {}

    import memee.engine.router as router
    import memee.engine.telemetry as telemetry

    def fake_briefing(session, project_path, task="", token_budget=None, **kw):
        seen["task"] = task
        return ""

    def fake_event(session, task, n, briefing_text="", session_id=None):
        seen["event_task"] = task
        seen["session_id"] = session_id

    monkeypatch.setattr(router, "smart_briefing", fake_briefing)
    monkeypatch.setattr(telemetry, "record_briefing_event", fake_event)
    monkeypatch.delenv("MEMEE_SESSION", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("MEMEE_QUIET", raising=False)
    return seen


def test_prompt_from_stdin_payload_becomes_the_task(monkeypatch, tmp_path):
    seen = _capture(monkeypatch)
    payload = {"prompt": "fix the flaky interview test", "session_id": "sess-42",
               "cwd": str(tmp_path), "hook_event_name": "UserPromptSubmit"}

    result = CliRunner().invoke(
        cli_mod.cli,
        ["brief", "--project", str(tmp_path), "--format", "compact",
         "--budget", "200", "--fast"],
        input=json.dumps(payload),
    )

    assert result.exit_code == 0, result.output
    assert seen["task"] == "fix the flaky interview test"
    assert seen["event_task"] == "fix the flaky interview test"
    # The payload was read once for the prompt and reused for the session id.
    assert seen["session_id"] == "sess-42"


def test_explicit_task_wins_over_payload(monkeypatch, tmp_path):
    seen = _capture(monkeypatch)
    result = CliRunner().invoke(
        cli_mod.cli,
        ["brief", "--project", str(tmp_path), "--task", "from argv",
         "--format", "compact", "--fast"],
        input=json.dumps({"prompt": "from stdin"}),
    )
    assert result.exit_code == 0, result.output
    assert seen["task"] == "from argv"


def test_long_prompt_is_capped(monkeypatch, tmp_path):
    seen = _capture(monkeypatch)
    CliRunner().invoke(
        cli_mod.cli,
        ["brief", "--project", str(tmp_path), "--format", "compact", "--fast"],
        input=json.dumps({"prompt": "x" * 50_000}),
    )
    assert len(seen["task"]) == cli_mod._HOOK_PROMPT_MAX_CHARS


def test_no_payload_means_no_task(monkeypatch, tmp_path):
    seen = _capture(monkeypatch)
    result = CliRunner().invoke(
        cli_mod.cli,
        ["brief", "--project", str(tmp_path), "--format", "compact", "--fast"],
        input="not json",
    )
    assert result.exit_code == 0, result.output
    assert seen["task"] == ""


def test_harness_notification_is_not_a_task(monkeypatch, tmp_path):
    seen = _capture(monkeypatch)
    note = ("<task-notification><task-id>a1</task-id><status>completed</status>"
            "<summary>Agent finished</summary></task-notification>")
    CliRunner().invoke(
        cli_mod.cli,
        ["brief", "--project", str(tmp_path), "--format", "compact", "--fast"],
        input=json.dumps({"prompt": note}),
    )
    assert seen["task"] == ""


def test_hook_no_longer_passes_the_nonexistent_variable():
    from memee.hooks_config import memee_hook_definitions

    cmd = memee_hook_definitions()["UserPromptSubmit"][0]["command"]
    assert "CLAUDE_USER_PROMPT" not in cmd
    assert "--task" not in cmd


def test_open_empty_stdin_does_not_hang(tmp_path):
    """An inherited pipe that never closes (``$( memee brief … )`` in a
    script, or ``ssh host memee brief``) must not block the briefing."""
    import os
    import subprocess
    import sys
    import time

    r, w = os.pipe()  # write end stays open: no data, no EOF
    try:
        t0 = time.time()
        proc = subprocess.run(
            [sys.executable, "-c",
             "from memee.cli import _read_hook_payload; print(_read_hook_payload())"],
            stdin=r, capture_output=True, text=True, timeout=20,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "{}"
        assert time.time() - t0 < 15
    finally:
        os.close(r)
        os.close(w)
