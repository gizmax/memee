"""Hook install uses the thin client (``memee-hook-brief``) when it exists."""

from __future__ import annotations

import os
import stat

from memee import hooks_config as hc


def _exe(path):
    path.write_text("#!/bin/sh\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_client_beside_memee_is_used(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    memee = _exe(bindir / "memee")
    client = _exe(bindir / "memee-hook-brief")
    monkeypatch.setattr(hc, "_hook_memee_command", lambda: str(memee))
    defs = hc.memee_hook_definitions()
    prompt_cmd = defs["UserPromptSubmit"][0]["command"]
    start_cmd = defs["SessionStart"][0]["command"]
    assert prompt_cmd.startswith(str(client) + " ")
    assert start_cmd.startswith(str(client) + " ")
    assert '--project "$CLAUDE_PROJECT_DIR"' in prompt_cmd
    assert "--budget 200 --format compact --fast" in prompt_cmd
    assert "--format compact --budget 300 --fast" in start_cmd
    assert defs["UserPromptSubmit"][0]["timeout"] == hc.BRIEF_HOOK_TIMEOUT
    # Stop / SessionEnd / catch-up stay on the full CLI.
    assert defs["Stop"][0]["command"] == f"{memee} learn --auto"


def test_missing_client_keeps_memee_brief(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    memee = _exe(bindir / "memee")
    monkeypatch.setattr(hc, "_hook_memee_command", lambda: str(memee))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    defs = hc.memee_hook_definitions()
    assert defs["UserPromptSubmit"][0]["command"].startswith(f"{memee} brief ")


def test_client_entries_are_recognised_as_memee_owned():
    assert hc._is_memee_entry({"type": "command",
                               "command": "/x/bin/memee-hook-brief --project . --budget 200"})
    assert hc._is_memee_entry({"type": "command", "command": "memee-hook-brief"})
    assert not hc._is_memee_entry({"type": "command", "command": "other-hook-brief --x"})


def test_reinstall_swaps_old_brief_for_the_client(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    memee = _exe(bindir / "memee")
    client = _exe(bindir / "memee-hook-brief")
    monkeypatch.setattr(hc, "_hook_memee_command", lambda: str(memee))
    old = {"hooks": {"UserPromptSubmit": [{"matcher": "", "hooks": [
        {"type": "command", "command": "memee brief --project . --budget 200 --format compact --fast"}
    ]}]}}
    merged = hc.merge_hooks(old)
    cmds = [e["command"] for b in merged["hooks"]["UserPromptSubmit"] for e in b["hooks"]]
    assert len(cmds) == 1 and cmds[0].startswith(str(client))
    assert os.path.basename(str(client)) == hc.HOOK_CLIENT_NAME
