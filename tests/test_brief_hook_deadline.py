"""A hook brief that overruns its deadline exits 0 with no output."""

import json
import os
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(
    not hasattr(__import__("signal"), "setitimer"), reason="needs SIGALRM"
)

_SCRIPT = r"""
import sys, time
import memee.cli as cli
import memee.engine.brief_terms as bt
# Simulate a saturated machine: the gate itself takes forever.
bt.hook_prompt_is_silent = lambda p: (time.sleep(30), False)[1]
sys.argv = ["memee", "brief", "--format", "compact", "--fast"]
cli.cli()
"""


def _run(tmp_path, deadline):
    env = dict(os.environ)
    env.update(
        MEMEE_BRIEF_HOOK_DEADLINE=str(deadline),
        MEMEE_DB_PATH=str(tmp_path / "m.db"),
    )
    payload = json.dumps(
        {"hook_event_name": "UserPromptSubmit", "prompt": "refactor router scoring"}
    )
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-c", _SCRIPT], input=payload, capture_output=True,
        text=True, env=env, timeout=60,
    )
    return proc, time.monotonic() - t0


def test_overrun_exits_silently_before_harness_timeout(tmp_path):
    proc, elapsed = _run(tmp_path, 1)
    assert proc.returncode == 0
    assert proc.stdout == ""
    assert elapsed < 10


def test_deadline_constant_is_below_hook_timeout():
    from memee.hooks_config import BRIEF_HOOK_TIMEOUT

    assert 8 < BRIEF_HOOK_TIMEOUT


def test_timer_is_disarmed_when_brief_returns_in_process(tmp_path, monkeypatch):
    """An in-process caller must not inherit a live SIGALRM timer.

    Regression: the timer outlived ``brief`` under CliRunner and ended the
    whole pytest process with exit code 0 a few seconds later.
    """
    import signal

    from click.testing import CliRunner

    from memee.cli import cli

    monkeypatch.setenv("MEMEE_BRIEF_HOOK_DEADLINE", "30")
    monkeypatch.setenv("MEMEE_DB_PATH", str(tmp_path / "m.db"))
    payload = json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "ok"})
    try:
        result = CliRunner().invoke(
            cli, ["brief", "--format", "compact", "--fast"], input=payload
        )
        assert result.exit_code == 0
        assert signal.getitimer(signal.ITIMER_REAL)[0] == 0
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
