"""Extended MCP client registry for ``memee doctor``.

``doctor.AI_TOOLS`` covers the four clients Memee shipped with (Claude
Code, Claude Desktop, Cursor, Windsurf) — all of them JSON files with an
``mcpServers`` object. The rest of the 2026 MCP client landscape does not
fit that shape: Codex CLI keeps its servers in TOML, Continue in YAML,
Zed under ``context_servers``, VS Code under ``servers``. This module
adds those five clients plus the non-JSON writers they need.

Three deliberate differences from ``AI_TOOLS``:

* **Paths are lazy.** Every path comes from a callable evaluated at call
  time rather than frozen at import. A changed ``$HOME`` (tests, sudo,
  containers) is picked up for free — no re-rooting shim required. The
  older ``AI_TOOLS`` constants need ``tests/conftest.py`` to rewrite them;
  nothing here does.
* **Per-OS branching lives in the path helpers** (``sys.platform`` /
  ``os.name``), evaluated once per call — not in runtime probes.
* **We refuse to write when we cannot write safely.** A settings file
  with ``//`` comments (Zed's default settings.json is nothing but
  comments) cannot survive a ``json.dumps`` round-trip, and a Continue
  ``config.yaml`` that already has an ``mcpServers:`` block cannot take a
  second top-level key. In both cases doctor prints the exact snippet to
  paste instead of silently mangling the file.

Every mutation makes a ``<file>.bak-memee`` copy first (once — the backup
is the *pre-Memee* original, so a second run never overwrites it with a
half-configured state), and every JSON rewrite is atomic (tmp +
``os.replace``).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tomllib
from pathlib import Path

# ── What we write ──

MCP_COMMAND = "memee"
MCP_ARGS = ["serve"]
BACKUP_SUFFIX = ".bak-memee"
BANNER = "# added by `memee doctor` — Memee MCP server"


def resolve_memee_command() -> str:
    """The command an MCP client should spawn to launch ``memee serve``.

    A bare ``"memee"`` only works when a client inherits a PATH that has it —
    which a ``pip install -e`` venv does NOT give to Codex/Cursor/etc. launched
    from another directory (the reported "Codex doesn't know" bug: the server
    never started). So resolve to an ABSOLUTE path whenever we can find one — it
    works regardless of the client's PATH. Falls back to the bare name only if
    nothing resolves (which shouldn't happen, since doctor itself is `memee`).
    """
    import os
    import shutil
    import sys

    exe = "memee.exe" if os.name == "nt" else "memee"
    # 1) On PATH now (global install or an activated venv) — realpath it.
    found = shutil.which("memee")
    if found and os.path.exists(found):
        return os.path.realpath(found)
    # 2) The entry point actually running (`.venv/bin/memee doctor`).
    argv0 = sys.argv[0] or ""
    if os.path.basename(argv0).lower().startswith("memee") and os.path.exists(argv0):
        return os.path.realpath(argv0)
    # 3) A console script beside the current interpreter.
    beside = os.path.join(os.path.dirname(sys.executable or ""), exe)
    if os.path.exists(beside):
        return os.path.realpath(beside)
    return MCP_COMMAND


def _stdio_entry() -> dict:
    """The ``{"command": ..., "args": [...]}`` block every client wants.

    Fresh dict/list each call so a caller mutating the result (or a test
    asserting on it) can't poison the next one.
    """
    return {"command": resolve_memee_command(), "args": list(MCP_ARGS)}


# ── Per-OS path helpers ──


def _appdata() -> Path:
    """Windows ``%APPDATA%`` (roaming), with a sane fallback."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata)
    return Path.home() / "AppData" / "Roaming"


def vscode_user_dir() -> Path:
    """VS Code's per-user profile directory.

    macOS  ``~/Library/Application Support/Code/User``
    Linux  ``~/.config/Code/User``
    Windows ``%APPDATA%/Code/User``
    """
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Code" / "User"
    if os.name == "nt":
        return _appdata() / "Code" / "User"
    return Path.home() / ".config" / "Code" / "User"


def zed_config_dir() -> Path:
    """Zed's config dir — ``~/.config/zed`` on both macOS and Linux."""
    if os.name == "nt":
        return _appdata() / "Zed"
    return Path.home() / ".config" / "zed"


def continue_dir() -> Path:
    return Path.home() / ".continue"


def continue_config_path() -> Path:
    """Whichever Continue config actually exists, else the YAML default.

    ``config.yaml`` is the current format, ``config.json`` the pre-1.0
    one. If both exist, YAML wins (that's what Continue itself prefers).
    If neither exists the YAML path comes back anyway — as a label for the
    report, not as a write target: doctor will not *create* a config.yaml,
    because Continue's schema requires ``name`` / ``version`` keys we have
    no business guessing.
    """
    base = continue_dir()
    yml = base / "config.yaml"
    if yml.exists():
        return yml
    jsn = base / "config.json"
    if jsn.exists():
        return jsn
    return yml


# ── Registry ──
#
# ``kind`` picks the reader/writer pair:
#   "json"     — merge ``config[config_key]["memee"] = {...}``
#   "toml"     — append a ``[mcp_servers.memee]`` table
#   "continue" — YAML-or-JSON, see _detect_continue / _configure_continue

CLIENTS: list[dict] = [
    {
        "id": "codex_cli",
        "name": "Codex CLI",
        "kind": "toml",
        "detect_path": lambda: Path.home() / ".codex",
        "config_path": lambda: Path.home() / ".codex" / "config.toml",
    },
    {
        "id": "gemini_cli",
        "name": "Gemini CLI",
        "kind": "json",
        "config_key": "mcpServers",
        "detect_path": lambda: Path.home() / ".gemini",
        "config_path": lambda: Path.home() / ".gemini" / "settings.json",
    },
    {
        "id": "continue",
        "name": "Continue",
        "kind": "continue",
        "detect_path": continue_dir,
        "config_path": continue_config_path,
    },
    {
        "id": "zed",
        "name": "Zed",
        "kind": "json",
        # Verified against zed.dev/docs/ai/mcp (2026-08): local servers are
        # flat — ``"command"`` is a *string*, not a ``{"path": ...}`` object.
        # The nested form was the pre-2025 schema and Zed no longer documents it.
        "config_key": "context_servers",
        "detect_path": zed_config_dir,
        "config_path": lambda: zed_config_dir() / "settings.json",
    },
    {
        "id": "vscode",
        "name": "VS Code (MCP)",
        "kind": "json",
        # Verified against code.visualstudio.com/docs/copilot/customization/
        # mcp-servers (2026-08): the user-level ``mcp.json`` uses ``servers``,
        # NOT ``mcpServers`` (that key belongs to Claude Desktop / Cursor).
        "config_key": "servers",
        "detect_path": vscode_user_dir,
        "config_path": lambda: vscode_user_dir() / "mcp.json",
    },
]

CLIENT_IDS = {c["id"] for c in CLIENTS}


def _spec(client_id: str) -> dict | None:
    return next((c for c in CLIENTS if c["id"] == client_id), None)


# ── File helpers ──


def _strip_jsonc(text: str) -> str:
    """Remove ``//`` and ``/* */`` comments, respecting string literals.

    Used for *reading* only. A file that needs this to parse is never
    rewritten — see ``_read_json`` mode ``"jsonc"``.
    """
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    esc = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    i += 1
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _read_json(path: Path) -> tuple[dict, str]:
    """Return ``(data, mode)``.

    mode is one of:
      ``missing`` — file absent or empty → safe to create from scratch
      ``strict``  — plain JSON → safe to merge and rewrite
      ``jsonc``   — only parses with comments stripped → read-only
      ``invalid`` — unparseable even then → read-only
    """
    if not path.exists():
        return {}, "missing"
    try:
        raw = path.read_text()
    except OSError:
        return {}, "invalid"
    if not raw.strip():
        return {}, "missing"
    try:
        data = json.loads(raw)
        return (data if isinstance(data, dict) else {}), "strict"
    except json.JSONDecodeError:
        pass
    try:
        data = json.loads(_strip_jsonc(raw))
        return (data if isinstance(data, dict) else {}), "jsonc"
    except (json.JSONDecodeError, ValueError):
        return {}, "invalid"


def _backup_once(path: Path) -> str | None:
    """Copy ``path`` to ``<path>.bak-memee`` unless that backup exists.

    Create-once semantics on purpose: the backup is meant to be the
    pre-Memee original. Refreshing it on every run would, on the second
    run, "back up" a file Memee had already edited.
    """
    if not path.exists():
        return None
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    if backup.exists():
        return str(backup)
    shutil.copy2(path, backup)
    return str(backup)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".memee-tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _append_text(path: Path, snippet: str) -> None:
    """Append ``snippet``, guaranteeing a newline boundary before it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text() if path.exists() else ""
    if existing and not existing.endswith("\n"):
        existing += "\n"
    _atomic_write(path, existing + snippet)


# ── Manual snippets (shown when doctor refuses to write) ──

def _toml_snippet() -> str:
    # Command resolved at write time (absolute path off PATH), not at import.
    return (
        f"{BANNER}\n[mcp_servers.memee]\n"
        f'command = "{resolve_memee_command()}"\n'
        f"args = {json.dumps(MCP_ARGS)}\n"
    )


def _yaml_snippet() -> str:
    return (
        f"{BANNER}\nmcpServers:\n  - name: memee\n"
        f"    command: {resolve_memee_command()}\n"
        f"    args:\n      - {MCP_ARGS[0]}\n"
    )


def manual_snippet(client_id: str) -> str:
    """The exact block a user should paste into this client's config."""
    spec = _spec(client_id)
    if spec is None:
        return ""
    if spec["kind"] == "toml":
        return _toml_snippet()
    if spec["kind"] == "continue":
        return _yaml_snippet()
    return json.dumps({spec["config_key"]: {"memee": _stdio_entry()}}, indent=2)


# ── Detection ──


def _detect_json(spec: dict) -> dict:
    path = spec["config_path"]()
    data, mode = _read_json(path)
    servers = data.get(spec["config_key"])
    configured = isinstance(servers, dict) and "memee" in servers
    reason = ""
    writable = mode in ("missing", "strict")
    if mode == "jsonc":
        reason = (
            f"{path.name} contains // comments — rewriting it would drop "
            "them, so doctor won't touch it"
        )
    elif mode == "invalid":
        reason = f"{path.name} is not valid JSON — fix the syntax, then rerun"
    return {
        "config_path": path,
        "config_exists": path.exists(),
        "configured": configured,
        "writable": writable,
        "reason": reason,
    }


def _toml_has_memee(text: str) -> bool | None:
    """True / False / None (unparseable)."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    servers = data.get("mcp_servers")
    return isinstance(servers, dict) and "memee" in servers


def _detect_toml(spec: dict) -> dict:
    path = spec["config_path"]()
    if not path.exists():
        return {
            "config_path": path,
            "config_exists": False,
            "configured": False,
            "writable": True,
            "reason": "",
        }
    try:
        text = path.read_text()
    except OSError:
        text = ""
    has = _toml_has_memee(text)
    if has is None:
        return {
            "config_path": path,
            "config_exists": True,
            "configured": False,
            "writable": False,
            "reason": (
                f"{path.name} is not valid TOML — appending to it would make "
                "things worse; fix the syntax, then rerun"
            ),
        }
    return {
        "config_path": path,
        "config_exists": True,
        "configured": has,
        "writable": True,
        "reason": "",
    }


def _yaml_module():
    """PyYAML if importable, else None. It is not a hard dependency."""
    try:
        import yaml  # type: ignore
    except Exception:
        return None
    return yaml


def _detect_continue(spec: dict) -> dict:
    path = spec["config_path"]()
    if not path.exists():
        return {
            "config_path": path,
            "config_exists": False,
            "configured": False,
            "writable": False,
            "reason": (
                "no config.yaml or config.json under ~/.continue — Continue's "
                "YAML schema needs name/version keys doctor won't invent; "
                "create the file, then rerun"
            ),
        }
    if path.name == "config.json":
        # The legacy JSON schema moved twice before 1.0 and Continue's own
        # docs now only cover YAML. Guessing the key would be a coin flip.
        return {
            "config_path": path,
            "config_exists": True,
            "configured": "memee" in _safe_text(path),
            "writable": False,
            "reason": (
                "legacy config.json — Continue's JSON MCP schema is no longer "
                "documented; migrate to config.yaml or drop a standalone "
                "block into ~/.continue/mcpServers/"
            ),
        }

    text = _safe_text(path)
    yaml = _yaml_module()
    if yaml is not None:
        try:
            data = yaml.safe_load(text) or {}
        except Exception:
            return {
                "config_path": path,
                "config_exists": True,
                "configured": False,
                "writable": False,
                "reason": f"{path.name} is not valid YAML — fix it, then rerun",
            }
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        configured = isinstance(servers, list) and any(
            isinstance(s, dict) and s.get("name") == "memee" for s in servers
        )
        has_block = servers is not None
    else:
        # No PyYAML: fall back to a text probe. Conservative in both
        # directions — a present ``mcpServers:`` key blocks the append.
        configured = "name: memee" in text
        has_block = "mcpServers:" in text

    if configured:
        return {
            "config_path": path,
            "config_exists": True,
            "configured": True,
            "writable": True,
            "reason": "",
        }
    if has_block:
        return {
            "config_path": path,
            "config_exists": True,
            "configured": False,
            "writable": False,
            "reason": (
                "config.yaml already has an mcpServers: block — a second "
                "top-level key would be a duplicate; add the entry by hand"
            ),
        }
    return {
        "config_path": path,
        "config_exists": True,
        "configured": False,
        "writable": True,
        "reason": "",
    }


def _safe_text(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


_DETECTORS = {
    "json": _detect_json,
    "toml": _detect_toml,
    "continue": _detect_continue,
}


def _codex_agents_hint() -> str:
    """Nudge (never an edit) about ``~/.codex/AGENTS.md``.

    Codex reads AGENTS.md as standing instructions. Memee's MCP tools are
    far more useful when the agent is *told* to consult them — but that
    file is the user's prose, and doctor does not rewrite prose.
    """
    agents = Path.home() / ".codex" / "AGENTS.md"
    if not agents.exists():
        return ""
    if "memee" in _safe_text(agents).lower():
        return ""
    return (
        f"{agents} exists but never mentions Memee. Consider adding: "
        '"Before non-trivial work call memee `get_briefing`; record patterns '
        'and anti-patterns you discover." (doctor will not edit AGENTS.md)'
    )


def detect_clients() -> list[dict]:
    """Detect every extended client, in ``doctor.detect_ai_tools()`` row shape.

    Extra keys beyond that shape: ``reason`` (why auto-fix is off) and
    ``manual_hint`` (paste-ready snippet). The report layer renders both;
    nothing else in doctor depends on them.
    """
    rows: list[dict] = []
    for spec in CLIENTS:
        detected = spec["detect_path"]().exists()
        state = {
            "config_path": spec["config_path"](),
            "config_exists": False,
            "configured": False,
            "writable": False,
            "reason": "",
        }
        if detected:
            state = _DETECTORS[spec["kind"]](spec)

        can_auto_fix = bool(
            detected and not state["configured"] and state["writable"]
        )
        manual_hint = ""
        if detected and not state["configured"] and not state["writable"]:
            manual_hint = manual_snippet(spec["id"])

        row = {
            "id": spec["id"],
            "name": spec["name"],
            "detected": detected,
            "config_exists": state["config_exists"],
            "configured": state["configured"],
            "config_path": str(state["config_path"]),
            "can_auto_fix": can_auto_fix,
            "supports_hooks": False,
            "hooks_configured": False,
            "reason": state["reason"],
            "manual_hint": manual_hint,
        }
        if manual_hint:
            # ``installer.py`` prints ``note`` for a detected tool it can't
            # configure (defaulting to "use via CLI", which would be a lie
            # here). ``print_doctor_report`` only reads ``note`` on
            # *configured* rows, so setting it here is invisible there.
            row["note"] = "needs a manual MCP entry — run: memee doctor"
        if spec["id"] == "codex_cli" and detected:
            hint = _codex_agents_hint()
            if hint:
                row["agents_hint"] = hint
        rows.append(row)
    return rows


# ── Configuration ──


def configure_client(client_id: str, *, dry_run: bool = False) -> dict:
    """Write the memee MCP entry into ``client_id``'s config.

    Returns ``{"ok", "wrote", "path", "backup_path", "reason"}``.
    ``ok=True, wrote=False`` means "already configured" — the file is not
    opened for writing at all, so a second run is a genuine no-op (no new
    backup, no reformat, no mtime bump).
    """
    spec = _spec(client_id)
    if spec is None:
        return {"ok": False, "wrote": False, "path": "", "backup_path": None,
                "reason": f"unknown client {client_id!r}"}

    state = _DETECTORS[spec["kind"]](spec)
    path = state["config_path"]
    base = {"ok": True, "wrote": False, "path": str(path),
            "backup_path": None, "reason": ""}

    if state["configured"]:
        base["reason"] = "already configured"
        return base
    if not state["writable"]:
        base["ok"] = False
        base["reason"] = state["reason"] or "not safe to write automatically"
        return base
    if dry_run:
        base["reason"] = "dry run — would write"
        return base

    backup = _backup_once(path)

    if spec["kind"] == "json":
        data, _mode = _read_json(path)
        bucket = data.get(spec["config_key"])
        if not isinstance(bucket, dict):
            bucket = {}
        bucket["memee"] = _stdio_entry()
        data[spec["config_key"]] = bucket
        _atomic_write(path, json.dumps(data, indent=2) + "\n")
    elif spec["kind"] == "toml":
        _append_text(path, "\n" + _toml_snippet())
    else:  # continue
        _append_text(path, "\n" + _yaml_snippet())

    base["wrote"] = True
    base["backup_path"] = backup
    return base


def configure_all_clients(*, dry_run: bool = False) -> list[dict]:
    """Configure every detected-but-unconfigured client that is safe to write."""
    done: list[dict] = []
    for row in detect_clients():
        if not row["can_auto_fix"]:
            continue
        result = configure_client(row["id"], dry_run=dry_run)
        result["tool"] = row["name"]
        result["tool_id"] = row["id"]
        done.append(result)
    return done
