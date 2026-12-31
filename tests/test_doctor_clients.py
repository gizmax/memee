"""Tests for the extended MCP client registry (``memee.doctor_clients``).

Five clients — Codex CLI, Gemini CLI, Continue, Zed, VS Code — across
three config formats (TOML, YAML, JSON) with four states each: not
detected, detected without a config, detected with Memee already wired,
and detected with a config we must not rewrite.

Everything runs against the isolated ``$HOME`` the autouse
``_isolate_home`` fixture in ``conftest.py`` provides. ``doctor_clients``
resolves every path through ``Path.home()`` *at call time*, so unlike
``doctor.AI_TOOLS`` it needs no re-rooting shim — patching ``$HOME`` is
enough. The two ``doctor.AI_TOOLS`` tests at the bottom lean on the
conftest shim instead, which is why they assert through ``doctor`` rather
than reconstructing paths.

The properties that actually matter and are asserted for every client:
  * detection is honest in all four states
  * a write produces the exact bytes the client's own docs specify
  * a ``.bak-memee`` backup of the *pre-Memee* file exists after a write
  * the second run is a byte-for-byte no-op (idempotence)
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from memee import doctor_clients as dc


# ── helpers ──


def _row(client_id: str) -> dict:
    rows = {r["id"]: r for r in dc.detect_clients()}
    return rows[client_id]


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _backup_of(path: Path) -> Path:
    return path.with_name(path.name + dc.BACKUP_SUFFIX)


def _assert_idempotent(client_id: str, path: Path) -> None:
    """A second configure must not touch the file at all."""
    before = path.read_bytes()
    result = dc.configure_client(client_id)
    assert result["ok"] is True
    assert result["wrote"] is False
    assert result["reason"] == "already configured"
    assert path.read_bytes() == before
    assert _row(client_id)["configured"] is True


# ── not-detected baseline (all five at once) ──


def test_nothing_detected_on_a_clean_home():
    """Empty $HOME → every client reports not detected, nothing auto-fixable."""
    for row in dc.detect_clients():
        assert row["detected"] is False, row
        assert row["configured"] is False, row
        assert row["can_auto_fix"] is False, row
        assert row["manual_hint"] == "", row


def test_configure_unknown_client_is_a_clean_failure():
    result = dc.configure_client("emacs")
    assert result["ok"] is False
    assert "unknown client" in result["reason"]


# ── Codex CLI (TOML) ──


def test_codex_detected_without_config():
    (Path.home() / ".codex").mkdir(parents=True)
    row = _row("codex_cli")
    assert row["detected"] is True
    assert row["config_exists"] is False
    assert row["configured"] is False
    assert row["can_auto_fix"] is True


def test_codex_configure_appends_table_and_keeps_existing_content():
    cfg = _write(
        Path.home() / ".codex" / "config.toml",
        'model = "gpt-5"\n\n[mcp_servers.other]\ncommand = "other"\n',
    )
    result = dc.configure_client("codex_cli")
    assert result["ok"] and result["wrote"]

    parsed = tomllib.loads(cfg.read_text())
    assert parsed["model"] == "gpt-5"                     # untouched
    assert parsed["mcp_servers"]["other"]["command"] == "other"   # untouched
    assert parsed["mcp_servers"]["memee"] == {
        "command": dc.resolve_memee_command(),
        "args": ["serve"],
    }
    # Backup holds the pre-Memee original.
    backup = _backup_of(cfg)
    assert backup.exists()
    assert "memee" not in backup.read_text()

    _assert_idempotent("codex_cli", cfg)


def test_codex_configure_creates_config_when_absent():
    (Path.home() / ".codex").mkdir(parents=True)
    result = dc.configure_client("codex_cli")
    cfg = Path.home() / ".codex" / "config.toml"
    assert result["wrote"] is True
    assert result["backup_path"] is None      # nothing existed to back up
    assert tomllib.loads(cfg.read_text())["mcp_servers"]["memee"]["args"] == ["serve"]
    _assert_idempotent("codex_cli", cfg)


def test_codex_already_configured_is_detected_not_rewritten():
    cfg = _write(
        Path.home() / ".codex" / "config.toml",
        '[mcp_servers.memee]\ncommand = "memee"\nargs = ["serve"]\n',
    )
    row = _row("codex_cli")
    assert row["configured"] is True
    assert row["can_auto_fix"] is False
    _assert_idempotent("codex_cli", cfg)
    assert not _backup_of(cfg).exists()   # no write ⇒ no backup


def test_codex_invalid_toml_is_never_appended_to():
    cfg = _write(Path.home() / ".codex" / "config.toml", "this = = broken\n")
    row = _row("codex_cli")
    assert row["can_auto_fix"] is False
    assert "not valid TOML" in row["reason"]
    assert row["manual_hint"].startswith("# added by")

    before = cfg.read_bytes()
    result = dc.configure_client("codex_cli")
    assert result["ok"] is False
    assert cfg.read_bytes() == before


def test_codex_agents_md_hint_is_a_nudge_not_an_edit():
    (Path.home() / ".codex").mkdir(parents=True)
    agents = _write(Path.home() / ".codex" / "AGENTS.md", "# House rules\n")
    row = _row("codex_cli")
    assert "AGENTS.md" in row["agents_hint"]
    assert agents.read_text() == "# House rules\n"   # untouched

    # Already mentions Memee → no nudge.
    agents.write_text("# House rules\nUse memee for briefings.\n")
    assert "agents_hint" not in _row("codex_cli")


# ── Gemini CLI (JSON, mcpServers) ──


def test_gemini_detected_without_config():
    (Path.home() / ".gemini").mkdir(parents=True)
    row = _row("gemini_cli")
    assert row["detected"] is True
    assert row["config_exists"] is False
    assert row["can_auto_fix"] is True


def test_gemini_configure_merges_and_preserves_other_keys():
    cfg = _write(
        Path.home() / ".gemini" / "settings.json",
        json.dumps({
            "theme": "dark",
            "mcpServers": {"weather": {"command": "weather-mcp"}},
        }),
    )
    assert dc.configure_client("gemini_cli")["wrote"] is True

    data = json.loads(cfg.read_text())
    assert data["theme"] == "dark"
    assert data["mcpServers"]["weather"] == {"command": "weather-mcp"}
    assert data["mcpServers"]["memee"] == {
        "command": dc.resolve_memee_command(), "args": ["serve"]}
    assert "memee" not in _backup_of(cfg).read_text()

    _assert_idempotent("gemini_cli", cfg)


def test_gemini_already_configured():
    _write(
        Path.home() / ".gemini" / "settings.json",
        json.dumps({"mcpServers": {"memee": {"command": "memee", "args": ["serve"]}}}),
    )
    row = _row("gemini_cli")
    assert row["configured"] is True
    assert row["can_auto_fix"] is False


# ── Zed (JSON, context_servers) ──


def test_zed_writes_the_flat_command_form():
    """Zed's current schema is flat: ``command`` is a string, not a
    ``{"path": ...}`` object (zed.dev/docs/ai/mcp, verified 2026-08)."""
    zed_dir = Path.home() / ".config" / "zed"
    zed_dir.mkdir(parents=True)
    result = dc.configure_client("zed")
    cfg = zed_dir / "settings.json"
    assert result["wrote"] is True

    data = json.loads(cfg.read_text())
    assert data["context_servers"]["memee"] == {
        "command": dc.resolve_memee_command(),
        "args": ["serve"],
    }
    _assert_idempotent("zed", cfg)


def test_zed_preserves_unrelated_settings():
    cfg = _write(
        Path.home() / ".config" / "zed" / "settings.json",
        json.dumps({"vim_mode": True, "context_servers": {"pg": {"command": "pg"}}}),
    )
    dc.configure_client("zed")
    data = json.loads(cfg.read_text())
    assert data["vim_mode"] is True
    assert data["context_servers"]["pg"]["command"] == "pg"
    assert "memee" in data["context_servers"]


def test_zed_settings_with_comments_are_never_rewritten():
    """Zed ships a settings.json that is almost entirely ``//`` comments.
    Round-tripping it through json.dumps would delete them, so doctor
    detects through the comments but refuses to write."""
    original = (
        "{\n"
        '  // Zed settings — see https://zed.dev/docs\n'
        '  "vim_mode": true /* inline */\n'
        "}\n"
    )
    cfg = _write(Path.home() / ".config" / "zed" / "settings.json", original)
    row = _row("zed")
    assert row["detected"] is True
    assert row["configured"] is False
    assert row["can_auto_fix"] is False
    assert "comments" in row["reason"]
    assert '"context_servers"' in row["manual_hint"]
    # installer.py prints ``note`` for a detected-but-unconfigurable tool;
    # its default ("use via CLI") would be wrong here.
    assert "manual MCP entry" in row["note"]

    result = dc.configure_client("zed")
    assert result["ok"] is False
    assert cfg.read_text() == original          # byte-for-byte untouched
    assert not _backup_of(cfg).exists()


def test_zed_detects_memee_through_comments():
    """Detection still has to work in a commented file — otherwise doctor
    would nag forever about a client that is already wired."""
    _write(
        Path.home() / ".config" / "zed" / "settings.json",
        '{\n  // my settings\n  "context_servers": {"memee": {"command": "memee"}}\n}\n',
    )
    row = _row("zed")
    assert row["configured"] is True
    assert row["manual_hint"] == ""


# ── VS Code (JSON, servers) ──


def test_vscode_uses_the_servers_key_not_mcpservers():
    """The user-level mcp.json key is ``servers``; ``mcpServers`` is the
    Claude Desktop / Cursor spelling and VS Code ignores it."""
    user_dir = dc.vscode_user_dir()
    user_dir.mkdir(parents=True)
    result = dc.configure_client("vscode")
    cfg = user_dir / "mcp.json"
    assert result["wrote"] is True

    data = json.loads(cfg.read_text())
    assert set(data) == {"servers"}
    assert data["servers"]["memee"] == {
        "command": dc.resolve_memee_command(), "args": ["serve"]}
    _assert_idempotent("vscode", cfg)


def test_vscode_user_dir_is_platform_branched(monkeypatch):
    """Path selection branches on sys.platform / os.name, not on probing.

    The Windows branch is asserted through a stubbed ``_appdata`` — a real
    ``Path("C:/…")`` can't be instantiated on a POSIX host, so the fake is
    built *before* ``os.name`` is patched.
    """
    fake_appdata = Path("/fake/AppData/Roaming")

    monkeypatch.setattr(dc.sys, "platform", "darwin")
    monkeypatch.setattr(dc.os, "name", "posix")
    assert dc.vscode_user_dir() == (
        Path.home() / "Library" / "Application Support" / "Code" / "User"
    )

    monkeypatch.setattr(dc.sys, "platform", "linux")
    assert dc.vscode_user_dir() == Path.home() / ".config" / "Code" / "User"
    assert dc.zed_config_dir() == Path.home() / ".config" / "zed"

    monkeypatch.setattr(dc.sys, "platform", "win32")
    monkeypatch.setattr(dc.os, "name", "nt")
    monkeypatch.setattr(dc, "_appdata", lambda: fake_appdata)
    assert dc.vscode_user_dir() == fake_appdata / "Code" / "User"
    assert dc.zed_config_dir() == fake_appdata / "Zed"


def test_appdata_prefers_the_env_var(monkeypatch):
    monkeypatch.setenv("APPDATA", str(Path.home() / "roaming"))
    assert dc._appdata() == Path.home() / "roaming"
    monkeypatch.delenv("APPDATA")
    assert dc._appdata() == Path.home() / "AppData" / "Roaming"


def test_vscode_merges_into_an_existing_mcp_json():
    user_dir = dc.vscode_user_dir()
    cfg = _write(
        user_dir / "mcp.json",
        json.dumps({"inputs": [], "servers": {"gh": {"type": "http", "url": "u"}}}),
    )
    dc.configure_client("vscode")
    data = json.loads(cfg.read_text())
    assert data["inputs"] == []
    assert data["servers"]["gh"]["url"] == "u"
    assert data["servers"]["memee"]["args"] == ["serve"]
    assert _backup_of(cfg).exists()


def test_vscode_broken_json_is_reported_not_overwritten():
    user_dir = dc.vscode_user_dir()
    cfg = _write(user_dir / "mcp.json", '{"servers": ')
    row = _row("vscode")
    assert row["can_auto_fix"] is False
    assert "not valid JSON" in row["reason"]
    assert dc.configure_client("vscode")["ok"] is False
    assert cfg.read_text() == '{"servers": '


# ── Continue (YAML / legacy JSON) ──


def test_continue_appends_mcpservers_block_when_absent():
    cfg = _write(
        Path.home() / ".continue" / "config.yaml",
        "name: my-config\nversion: 0.0.1\nschema: v1\n",
    )
    result = dc.configure_client("continue")
    assert result["wrote"] is True

    yaml = pytest.importorskip("yaml")
    data = yaml.safe_load(cfg.read_text())
    assert data["name"] == "my-config"        # untouched
    assert data["mcpServers"] == [
        {"name": "memee", "command": dc.resolve_memee_command(), "args": ["serve"]}
    ]
    assert "mcpServers" not in _backup_of(cfg).read_text()
    _assert_idempotent("continue", cfg)


def test_continue_existing_mcpservers_block_gets_a_hint_not_a_duplicate_key():
    """Appending a second top-level ``mcpServers:`` would make the YAML
    invalid, and rewriting the doc would drop the user's comments. Hint."""
    original = "name: my-config\nmcpServers:\n  - name: sqlite\n    command: npx\n"
    cfg = _write(Path.home() / ".continue" / "config.yaml", original)
    row = _row("continue")
    assert row["detected"] is True
    assert row["configured"] is False
    assert row["can_auto_fix"] is False
    assert "mcpServers" in row["reason"]
    assert "name: memee" in row["manual_hint"]

    assert dc.configure_client("continue")["ok"] is False
    assert cfg.read_text() == original


def test_continue_already_configured():
    _write(
        Path.home() / ".continue" / "config.yaml",
        "mcpServers:\n  - name: memee\n    command: memee\n    args:\n      - serve\n",
    )
    row = _row("continue")
    assert row["configured"] is True
    assert row["can_auto_fix"] is False


def test_continue_legacy_config_json_is_hint_only():
    original = '{"models": []}'
    cfg = _write(Path.home() / ".continue" / "config.json", original)
    row = _row("continue")
    assert row["detected"] is True
    assert row["config_path"].endswith("config.json")
    assert row["can_auto_fix"] is False
    assert "legacy config.json" in row["reason"]
    assert dc.configure_client("continue")["ok"] is False
    assert cfg.read_text() == original


def test_continue_prefers_yaml_when_both_exist():
    _write(Path.home() / ".continue" / "config.json", "{}")
    _write(Path.home() / ".continue" / "config.yaml", "name: x\n")
    assert _row("continue")["config_path"].endswith("config.yaml")


def test_continue_dir_without_any_config_is_hint_only():
    (Path.home() / ".continue").mkdir(parents=True)
    row = _row("continue")
    assert row["detected"] is True
    assert row["can_auto_fix"] is False
    assert "name/version" in row["reason"]
    # The path is still reported (as a label, not a write target) so the
    # user knows where the snippet belongs.
    assert row["config_path"].endswith("config.yaml")
    assert not (Path.home() / ".continue" / "config.yaml").exists()


# ── dry run ──


def test_dry_run_writes_nothing_anywhere():
    (Path.home() / ".codex").mkdir(parents=True)
    (Path.home() / ".gemini").mkdir(parents=True)
    results = dc.configure_all_clients(dry_run=True)
    assert {r["tool_id"] for r in results} == {"codex_cli", "gemini_cli"}
    for r in results:
        assert r["ok"] is True and r["wrote"] is False
        assert r["reason"] == "dry run — would write"
    assert not (Path.home() / ".codex" / "config.toml").exists()
    assert not (Path.home() / ".gemini" / "settings.json").exists()


def test_configure_all_clients_skips_unsafe_targets():
    (Path.home() / ".gemini").mkdir(parents=True)
    _write(Path.home() / ".continue" / "config.json", "{}")   # hint-only
    ids = {r["tool_id"] for r in dc.configure_all_clients()}
    assert ids == {"gemini_cli"}


# ── JSONC stripper ──


@pytest.mark.parametrize(
    "raw,expected",
    [
        ('{"a": 1} // trailing', {"a": 1}),
        ('{/* lead */ "a": 1}', {"a": 1}),
        ('{"url": "https://x.dev//y"}', {"url": "https://x.dev//y"}),
        ('{"s": "not /* a */ comment"}', {"s": "not /* a */ comment"}),
        (r'{"s": "esc \" // still string"}', {"s": 'esc " // still string'}),
    ],
)
def test_strip_jsonc_respects_string_literals(raw, expected):
    assert json.loads(dc._strip_jsonc(raw)) == expected


# ── integration with doctor ──


def test_doctor_reports_and_fixes_the_new_clients():
    from memee import doctor

    (Path.home() / ".codex").mkdir(parents=True)
    (Path.home() / ".gemini").mkdir(parents=True)

    rows = {r["id"]: r for r in doctor.detect_ai_tools()}
    for client_id in dc.CLIENT_IDS:
        assert client_id in rows, f"{client_id} missing from detect_ai_tools()"
    assert rows["codex_cli"]["detected"] is True
    assert rows["codex_cli"]["supports_hooks"] is False

    # doctor.configure_tool delegates unknown ids to the client registry.
    assert doctor.configure_tool("codex_cli") is True
    assert doctor.configure_tool("gemini_cli") is True
    assert doctor.configure_tool("nonexistent_tool") is False

    rows = {r["id"]: r for r in doctor.detect_ai_tools()}
    assert rows["codex_cli"]["configured"] is True
    assert rows["gemini_cli"]["configured"] is True


def test_doctor_report_renders_manual_hints(capsys):
    from memee import doctor

    _write(
        Path.home() / ".config" / "zed" / "settings.json",
        '{\n  // hello\n  "vim_mode": true\n}\n',
    )
    results = {
        "tools": doctor.detect_ai_tools(),
        "database": {"exists": False},
        "knowledge": {"empty": True},
        "issues": [],
        "fixed": [],
    }
    doctor.print_doctor_report(results)
    out = capsys.readouterr().out
    assert "Manual setup:" in out
    assert "context_servers" in out


def test_run_doctor_flags_manual_clients_as_issues(monkeypatch):
    from memee import doctor

    _write(
        Path.home() / ".config" / "zed" / "settings.json",
        '{\n  // hello\n  "vim_mode": true\n}\n',
    )
    monkeypatch.setattr(doctor, "get_install_health", lambda: {"installs": [], "count": 0, "multi": False})
    monkeypatch.setattr(doctor, "_update_status_for_report", lambda: {})

    results = doctor.run_doctor(auto_fix=False, install_hooks=False)
    kinds = {(i["type"], i.get("tool_id")) for i in results["issues"]}
    assert ("tool_manual_config", "zed") in kinds


# ── doctor.AI_TOOLS: per-OS paths for the four classic clients ──


def test_app_support_branches_per_os(monkeypatch):
    from memee import doctor

    fake_appdata = Path("/fake/AppData/Roaming")

    monkeypatch.setattr(doctor.sys, "platform", "darwin")
    monkeypatch.setattr(doctor.os, "name", "posix")
    assert doctor._app_support("Claude") == (
        Path.home() / "Library" / "Application Support" / "Claude"
    )

    monkeypatch.setattr(doctor.sys, "platform", "linux")
    assert doctor._app_support("Cursor") == Path.home() / ".config" / "Cursor"

    monkeypatch.setattr(doctor.sys, "platform", "win32")
    monkeypatch.setattr(doctor.os, "name", "nt")
    monkeypatch.setattr(doctor, "_appdata", lambda: fake_appdata)
    assert doctor._app_support("Windsurf") == fake_appdata / "Windsurf"


def test_classic_tools_still_configure(tmp_path):
    """Regression guard: the AI_TOOLS path (conftest re-roots its frozen
    Path constants) must keep working alongside the new registry."""
    from memee import doctor

    claude_desktop = {t["id"]: t for t in doctor.AI_TOOLS}["claude_desktop"]
    claude_desktop["detect_path"].mkdir(parents=True, exist_ok=True)

    assert doctor.configure_tool("claude_desktop") is True
    data = json.loads(claude_desktop["config_path"].read_text())
    assert data["mcpServers"]["memee"] == {
        "command": dc.resolve_memee_command(), "args": ["serve"]}


def test_resolve_memee_command_returns_absolute_off_path(tmp_path, monkeypatch):
    """A client launched from another dir with a bare PATH must still find
    memee — so off PATH we resolve to an absolute path, not the bare name.
    (The reported "Codex doesn't know" bug: bare `command = "memee"` never
    started the server from a pip-install-e venv.)"""
    import shutil
    import sys

    fake = tmp_path / "bin" / "memee"
    fake.parent.mkdir(parents=True)
    fake.write_text("#!/bin/sh\n")

    # Not on PATH; the running entry point IS a memee binary.
    monkeypatch.setattr(shutil, "which", lambda _n: None)
    monkeypatch.setattr(sys, "argv", [str(fake), "doctor"])

    cmd = dc.resolve_memee_command()
    assert cmd == str(fake.resolve())
    assert cmd != "memee"

    # And every stdio entry the writers emit carries that resolved command.
    assert dc._stdio_entry()["command"] == str(fake.resolve())
    assert f'command = "{fake.resolve()}"' in dc._toml_snippet()
