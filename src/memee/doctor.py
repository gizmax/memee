"""Memee Doctor: health check, AI tool detection, auto-configuration.

Scans the system for:
- Database health (size, FTS index, embeddings)
- AI tools installed (Claude Code, Cursor, Windsurf, Claude Desktop, Codex CLI,
  Gemini CLI, Continue, Zed, VS Code, Ollama)
- MCP configuration status for each tool
- Team connection status
- Knowledge health (maturity distribution, stale memories)

Auto-fixes:
- Missing MCP configurations
- Missing embeddings
- Stale hypotheses warning
"""

from __future__ import annotations

import json
import os
import shutil
import importlib.util
import subprocess
import sys
from datetime import datetime
from pathlib import Path

# ── ANSI ──
class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    RED = "\033[31m"
    CYAN = "\033[36m"
    BGREEN = "\033[92m"
    BYELLOW = "\033[93m"
    BRED = "\033[91m"
    BCYAN = "\033[96m"


# ── AI Tool Registry ──
#
# These four are the "classic" clients: all of them keep MCP servers in a
# JSON file under an ``mcpServers`` object, so one reader and one writer
# cover the lot. Everything else (Codex CLI's TOML, Continue's YAML, Zed's
# ``context_servers``, VS Code's ``servers``) lives in ``doctor_clients``
# and is appended by ``detect_ai_tools`` below.
#
# The paths are import-time constants — ``tests/conftest.py`` re-roots the
# Path values in this list onto a tmp $HOME. Keep every path a plain
# ``Path`` at the top level of its dict so that shim keeps working.


def _appdata() -> Path:
    """Windows ``%APPDATA%`` (roaming), with a sane fallback."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata)
    return Path.home() / "AppData" / "Roaming"


def _app_support(app: str) -> Path:
    """Per-OS "application support" directory for a desktop app.

    macOS   ``~/Library/Application Support/<app>``
    Windows ``%APPDATA%/<app>``
    Linux   ``~/.config/<app>``

    Branching on ``sys.platform`` / ``os.name`` here — at definition time —
    keeps the rest of doctor free of platform probes.
    """
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / app
    if os.name == "nt":
        return _appdata() / app
    return Path.home() / ".config" / app


AI_TOOLS = [
    {
        "id": "claude_code",
        "name": "Claude Code",
        "detect_path": Path.home() / ".claude",
        "config_path": Path.home() / ".claude" / "settings.json",
        # Claude Code takes hooks from settings.json but user-wide MCP servers
        # only from ~/.claude.json (where ``claude mcp add -s user`` writes).
        "mcp_path": Path.home() / ".claude.json",
        "config_key": "mcpServers",
        "mcp_entry": {"memee": {"command": "memee", "args": ["serve"]}},
        # Hooks: Claude Code's harness runs commands on SessionStart /
        # UserPromptSubmit / Stop. This is what makes Memee fully automatic.
        "supports_hooks": True,
    },
    {
        "id": "claude_desktop",
        "name": "Claude Desktop",
        # macOS ~/Library/Application Support/Claude, Windows %APPDATA%/Claude,
        # Linux ~/.config/Claude (the unofficial builds follow XDG).
        "detect_path": _app_support("Claude"),
        "config_path": _app_support("Claude") / "claude_desktop_config.json",
        "config_key": "mcpServers",
        "mcp_entry": {"memee": {"command": "memee", "args": ["serve"]}},
        # Claude Desktop has no hook system — purely MCP-driven.
        "supports_hooks": False,
    },
    {
        "id": "cursor",
        "name": "Cursor",
        # The app data dir moves per OS; ~/.cursor/mcp.json does not.
        "detect_path": _app_support("Cursor"),
        "config_path": Path.home() / ".cursor" / "mcp.json",
        "config_key": "mcpServers",
        "mcp_entry": {"memee": {"command": "memee", "args": ["serve"]}},
        # Cursor's mcp.json (~/.cursor/mcp.json) accepts mcpServers but has
        # no harness-level hooks block as of 2026-04. MCP-only.
        "supports_hooks": False,
    },
    {
        "id": "windsurf",
        "name": "Windsurf",
        # Same story as Cursor: app dir is per-OS, config path is not.
        "detect_path": _app_support("Windsurf"),
        "config_path": Path.home() / ".codeium" / "windsurf" / "mcp_config.json",
        "config_key": "mcpServers",
        "mcp_entry": {"memee": {"command": "memee", "args": ["serve"]}},
        # Windsurf's mcp_config.json is MCP-only — no hook system.
        "supports_hooks": False,
    },
]

CLI_TOOLS = [
    {
        "id": "ollama",
        "name": "Ollama",
        "detect_cmd": "ollama",
        "note": "Use via CLI: memee search 'query' — pipe to ollama",
    },
]


# ── Multi-install detection ──
#
# v2.0.1: many users hit "No such command 'pack'" errors after upgrading
# memee via pipx — because their shell still resolves an older
# ``/opt/homebrew/bin/memee`` (installed earlier with ``pip install`` against
# Homebrew Python) before the pipx shim. Detecting this and pointing at the
# specific Python whose pip needs to drop the shadow is more useful than
# any other doctor output we ship.

# Cache the scan within a single Python invocation. The detector runs in
# both ``--version`` and ``setup`` pre-flight; doing the PATH walk once is
# enough.
_MEMEE_INSTALL_CACHE: list[dict] | None = None


def _classify_install(path: str, shebang_python: str | None) -> str:
    """Heuristic — ``pipx`` / ``homebrew-python`` / ``user-pip`` / ``system-python`` / ``unknown``.

    We classify on the path of the *Python* the binary is bound to (read
    from the shebang), falling back to the binary path itself when the
    shebang is unreadable.
    """
    home = str(Path.home())
    candidates = [shebang_python, path]
    for cand in candidates:
        if not cand:
            continue
        # pipx venvs live under ~/.local/pipx (Linux/macOS) or
        # ~/Library/Application Support/pipx (rare). Either way the path
        # contains the literal "pipx".
        if "pipx" in cand:
            return "pipx"
        # Homebrew Python on macOS lives under /opt/homebrew (Apple Silicon)
        # or /usr/local/Cellar (Intel). Linuxbrew uses /home/linuxbrew.
        if (
            cand.startswith("/opt/homebrew/")
            or cand.startswith("/usr/local/Cellar/")
            or cand.startswith("/home/linuxbrew/")
        ):
            return "homebrew-python"
        # ``pip install --user`` lands binaries in ~/.local/bin and Python
        # imports in ~/.local/lib/pythonX.Y/site-packages. We can't rely on
        # ~/.local/bin alone because pipx also drops shims there — but the
        # *shebang* will point at the user's site-python, not a pipx venv.
        if cand.startswith(home + "/.local/lib") or cand.startswith(
            home + "/Library/Python/"
        ):
            return "user-pip"
        # Distro Python.
        if cand in ("/usr/bin/python", "/usr/bin/python3") or cand.startswith(
            "/usr/bin/"
        ):
            return "system-python"
    return "unknown"


def _read_shebang(path: str) -> str | None:
    """Read the first ~200 bytes of ``path``, return the interpreter path
    from a ``#!`` shebang, or None if the file can't be read or doesn't
    start with one. Handles broken symlinks, binaries, and permission errors.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(200)
    except (OSError, PermissionError):
        return None
    if not head.startswith(b"#!"):
        return None
    # First line, after the "#!"
    first_line = head.split(b"\n", 1)[0][2:].strip()
    if not first_line:
        return None
    try:
        decoded = first_line.decode("utf-8", errors="replace")
    except Exception:
        return None
    # ``#!/usr/bin/env python3`` → interpreter is the second token
    parts = decoded.split()
    if not parts:
        return None
    if parts[0].endswith("/env") and len(parts) >= 2:
        # ``env python3`` — return ``python3``; classification will fall
        # back to the binary path since this gives us no install hint.
        return parts[1]
    return parts[0]


_VERSION_RE = None


def _query_version(path: str) -> str | None:
    """Run ``<path> --version`` and return a clean version string, or None.

    Older memee versions (pre-2.0.1) didn't have a top-level ``--version``
    option and Click responds with a multi-line "No such option" error. We
    tolerate that — if the output doesn't look like a single version line,
    we return None so the report shows ``v?`` rather than splatting the
    whole error into the table.
    """
    global _VERSION_RE
    if _VERSION_RE is None:
        import re as _re

        # Match a version-like first line: optional "memee" / "memee," prefix,
        # then a token containing at least one digit and dots/letters.
        _VERSION_RE = _re.compile(
            r"^(?:memee[, ]+(?:version\s+)?)?(\d[\w.\-+]*)\s*$",
            _re.IGNORECASE,
        )

    # Recursion guard (v2.4.7): pass MEMEE_SKIP_INSTALL_SCAN=1 so the child
    # binary's --version callback short-circuits to the bare version line
    # instead of recursively scanning PATH and spawning grandchildren.
    # Without this, three memees on PATH × N depth = 3^N processes — the
    # v2.4.6 live-install fork-bomb. The env is structural: even a future
    # caller of _query_version is safe.
    child_env = {**os.environ, "MEMEE_SKIP_INSTALL_SCAN": "1"}
    try:
        result = subprocess.run(
            [path, "--version"],
            capture_output=True,
            timeout=5,
            text=True,
            env=child_env,
        )
    except (subprocess.TimeoutExpired, OSError, FileNotFoundError):
        return None

    # If --version isn't recognised, exit code is nonzero and stderr holds
    # a Click error. Don't try to parse — older memee never emitted a
    # version, so just return None.
    if result.returncode != 0:
        return None

    output = (result.stdout or "").strip()
    if not output:
        return None

    # Strip ANSI just in case some future memee colours the version line.
    import re as _re_local

    output = _re_local.sub(r"\x1b\[[0-9;]*m", "", output).strip()

    # Check the first non-empty line. v2.0.1 ``--version`` prints multiple
    # lines ("memee 2.0.1\n  installed: …") — only the first matters.
    first = output.split("\n", 1)[0].strip()
    m = _VERSION_RE.match(first)
    if m:
        return m.group(1)

    # Fallback: if the line looks like ``<prog> <version>`` with a digit,
    # return the last token. Anything multi-line or weird → None.
    if "\n" in output:
        return None
    tokens = first.split()
    if tokens:
        last = tokens[-1]
        if any(ch.isdigit() for ch in last):
            return last
    return None


def detect_memee_installs(*, use_cache: bool = True) -> list[dict]:
    """Scan PATH for every memee binary the shell can find.

    Returns list of ``{path, real_path, mtime, version, install_kind,
    shebang_python}`` sorted by PATH order. Distinct entries are deduplicated
    on ``realpath`` so a Homebrew → pipx symlink doesn't trigger a warning.

    Edge cases handled:
    - Missing PATH directories
    - Broken symlinks (file not readable but listed)
    - Files without read permission
    - Files that aren't actually Python scripts (no shebang)
    - PATH entries that aren't directories
    """
    global _MEMEE_INSTALL_CACHE
    if use_cache and _MEMEE_INSTALL_CACHE is not None:
        return _MEMEE_INSTALL_CACHE

    binary_name = "memee.exe" if os.name == "nt" else "memee"
    seen_paths: set[str] = set()
    seen_realpaths: set[str] = set()
    results: list[dict] = []

    path_env = os.environ.get("PATH", "")
    for entry in path_env.split(os.pathsep):
        if not entry:
            continue
        candidate = os.path.join(entry, binary_name)
        try:
            if not os.path.isfile(candidate):
                continue
        except OSError:
            # Broken/unreadable PATH entry — skip silently.
            continue
        if candidate in seen_paths:
            continue
        seen_paths.add(candidate)

        # Dedup on realpath so a symlink chain → one install isn't warned on.
        try:
            real = os.path.realpath(candidate)
        except OSError:
            real = candidate
        if real in seen_realpaths:
            continue
        seen_realpaths.add(real)

        # mtime is best-effort; broken file → 0.
        try:
            mtime = os.path.getmtime(candidate)
        except OSError:
            mtime = 0.0

        shebang_python = _read_shebang(real) or _read_shebang(candidate)
        version = _query_version(candidate)
        install_kind = _classify_install(real, shebang_python)

        results.append(
            {
                "path": candidate,
                "real_path": real,
                "mtime": mtime,
                "version": version,
                "install_kind": install_kind,
                "shebang_python": shebang_python,
            }
        )

    _MEMEE_INSTALL_CACHE = results
    return results


def _install_kind_label(kind: str) -> str:
    """Human-friendly label for an install_kind."""
    return {
        "pipx": "pipx",
        "homebrew-python": "Homebrew Python",
        "user-pip": "user pip",
        "system-python": "system Python",
        "unknown": "unknown",
    }.get(kind, kind)


def _fix_hint(active: dict, shadowed: dict) -> list[str]:
    """Return shell commands the user can run to drop the shadowing install.

    ``active`` is what the shell currently resolves; ``shadowed`` is the
    upgraded one being hidden. The fix targets ``active``: that's the one
    we want gone (or moved off PATH).
    """
    kind = active["install_kind"]
    shebang = active.get("shebang_python")
    if kind == "homebrew-python":
        py = shebang or "/opt/homebrew/bin/python3"
        return [
            f"{py} -m pip uninstall memee",
            "rehash   # or: open a new shell",
        ]
    if kind == "user-pip":
        py = shebang or "python3"
        return [
            f"{py} -m pip uninstall memee",
            "rehash   # or: open a new shell",
        ]
    if kind == "system-python":
        py = shebang or "/usr/bin/python3"
        return [
            f"sudo {py} -m pip uninstall memee   # if pip-managed",
            "# or remove the binary directly:",
            f"sudo rm {active['path']}",
        ]
    if kind == "pipx":
        # Two pipx installs in different homes. No safe scripted fix.
        return [
            "# Two pipx installs detected — uncommon. Pick one:",
            f"pipx uninstall memee   # run with the right HOME for {active['path']}",
        ]
    # Unknown — be conservative.
    return [
        f"# Unknown install kind for {active['path']}.",
        f"# Inspect the shebang ({shebang or 'none'}) and uninstall via that pip,",
        f"# or as a last resort: rm {active['path']}",
        "# (Removing the file may break that Python's `import memee`.)",
    ]


def _parse_version_tuple(version: str | None) -> tuple[int, ...] | None:
    """Parse a version string like ``2.0.1`` into ``(2, 0, 1)`` for ordered
    comparison. Returns None if the string isn't recognisable as a version,
    so we can treat "unknown version" as "definitely older" downstream.

    We don't pull in ``packaging`` for this — the version strings we get
    from `memee --version` are dotted-numeric with maybe a ``.devN`` /
    ``.rcN`` suffix. Stripping non-digit suffixes from each component is
    enough for the only thing we use this for: "is the active install older
    than the shadowed one".
    """
    if not version:
        return None
    parts: list[int] = []
    for chunk in version.split("."):
        digits = ""
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            return None
        parts.append(int(digits))
    return tuple(parts) if parts else None


def _pip_required_by(python_path: str, package: str = "memee") -> list[str] | None:
    """Return the list of packages that depend on ``package`` in this Python.

    Runs ``<python> -m pip show <package>`` and parses the ``Required-by:``
    line. Empty list = nothing depends on it (safe to uninstall). None =
    couldn't run pip (don't auto-fix; let the user handle it manually).
    """
    try:
        result = subprocess.run(
            [python_path, "-m", "pip", "show", package],
            capture_output=True,
            timeout=10,
            text=True,
        )
    except (subprocess.TimeoutExpired, OSError, FileNotFoundError):
        return None
    if result.returncode != 0:
        return None
    for line in (result.stdout or "").splitlines():
        if line.startswith("Required-by:"):
            tail = line[len("Required-by:"):].strip()
            if not tail:
                return []
            return [p.strip() for p in tail.split(",") if p.strip()]
    return None


def _can_safely_remove(
    active: dict, shadowed: list[dict]
) -> tuple[bool, str]:
    """Decide whether we're allowed to ``pip uninstall`` the active binary.

    Returns ``(ok, reason)``. ``ok=True`` means doctor will run the
    uninstall as part of auto-fix. Otherwise ``reason`` is the human-readable
    "why not", shown in the report so the user understands why doctor left
    a manual hint instead.
    """
    kind = active.get("install_kind")
    if kind not in ("homebrew-python", "user-pip"):
        return False, (
            f"active install is {_install_kind_label(kind)} — "
            "doctor only auto-removes pip-managed installs (Homebrew "
            "Python or user pip)"
        )

    shebang = active.get("shebang_python")
    if not shebang or not os.path.isfile(shebang):
        return False, (
            "can't locate the Python interpreter for the active install "
            "(no readable shebang)"
        )

    if not shadowed:
        return False, "no shadowed install to fall back to"
    target = shadowed[0]

    active_v = _parse_version_tuple(active.get("version"))
    target_v = _parse_version_tuple(target.get("version"))
    # If we can't read the active version (broken editable / pre-2.0.1
    # install), we treat it as the older one — that case is *exactly* what
    # this fix exists for, so refusing on missing version would defeat it.
    if active_v is not None and target_v is not None and active_v >= target_v:
        return False, (
            f"active v{active.get('version')} is not older than shadowed "
            f"v{target.get('version')} — doctor won't downgrade"
        )
    if target_v is None:
        return False, (
            "shadowed install doesn't report a version — doctor needs a "
            "known-good fallback before removing the active one"
        )

    deps = _pip_required_by(shebang)
    if deps is None:
        return False, (
            f"couldn't run `{shebang} -m pip show memee` to verify safety"
        )
    if deps:
        return False, (
            f"other packages depend on memee in this Python: {', '.join(deps)}"
        )
    return True, ""


def _uninstall_active(active: dict, *, dry_run: bool) -> dict:
    """Run ``<python> -m pip uninstall -y memee`` for the active install.

    Returns ``{"ok": bool, "stdout": str, "stderr": str, "returncode": int,
    "command": list[str], "dry_run": bool}``. The caller decides what to do
    with failures — we don't raise so doctor's report can show pip's actual
    error rather than a generic traceback.
    """
    python_path = active.get("shebang_python") or ""
    cmd = [python_path, "-m", "pip", "uninstall", "-y", "memee"]
    # PEP 668: Homebrew Python (and an increasing number of distro-shipped
    # Pythons) blocks pip outside venvs unless ``--break-system-packages``
    # is passed. We add it for the kinds we already gate to "pip-managed,
    # safe to uninstall" — without the flag the auto-fix dies on
    # ``error: externally-managed-environment``.
    if active.get("install_kind") == "homebrew-python":
        cmd.append("--break-system-packages")
    if dry_run:
        return {
            "ok": True,
            "stdout": "",
            "stderr": "",
            "returncode": 0,
            "command": cmd,
            "dry_run": True,
        }
    try:
        result = subprocess.run(
            cmd, capture_output=True, timeout=60, text=True
        )
    except (subprocess.TimeoutExpired, OSError, FileNotFoundError) as e:
        return {
            "ok": False,
            "stdout": "",
            "stderr": f"{type(e).__name__}: {e}",
            "returncode": -1,
            "command": cmd,
            "dry_run": False,
        }
    return {
        "ok": result.returncode == 0,
        "stdout": result.stdout or "",
        "stderr": result.stderr or "",
        "returncode": result.returncode,
        "command": cmd,
        "dry_run": False,
    }


def get_install_health() -> dict:
    """Snapshot the multi-install state for the report layer."""
    installs = detect_memee_installs()
    return {
        "installs": installs,
        "count": len(installs),
        "multi": len(installs) > 1,
    }


def _update_status_for_report() -> dict:
    """Return a small dict the doctor report layer can render without
    importing ``update_check``. Stays compatible with the existing report
    code that does ``results.get("update") or {}``.
    """
    try:
        from memee.update_check import check
        s = check()
    except Exception:
        # Update check has its own swallowing, but a dependency import
        # error during ``import memee.update_check`` would still propagate
        # — guard against that too. Better to skip the section than to
        # break ``memee doctor``.
        return {}
    return {
        "available": s.available,
        "current": s.current,
        "latest": s.latest,
        "checked_at": s.checked_at,
        "source": s.source,
    }


# Hook-less clients can only be reached through the MCP protocol text, so
# the honest question for them is not "configured?" but "does the model there
# ever call us?". Labels are what ``provenance`` stamps on reads and writes.
MCP_ONLY_AGENT_LABELS = {
    "claude_desktop": ("claude-desktop",),
    "cursor": ("cursor",),
    "windsurf": ("windsurf",),
}


def mcp_activity(labels: tuple[str, ...], days: int = 30) -> int | None:
    """Tool calls (reads + writes) stamped with any of ``labels`` in ``days``.

    ``None`` when the DB cannot be read — doctor must never fail on this.
    """
    from datetime import datetime, timedelta

    try:
        from sqlalchemy import func

        from memee.storage.database import get_session, init_db
        from memee.storage.models import AuditEvent, SearchEvent

        since = datetime.now() - timedelta(days=days)
        session = get_session(init_db())
        try:
            reads = session.query(func.count(SearchEvent.id)).filter(
                SearchEvent.actor_agent.in_(labels),
                SearchEvent.created_at >= since,
            ).scalar() or 0
            writes = session.query(func.count(AuditEvent.id)).filter(
                AuditEvent.actor_agent.in_(labels),
                AuditEvent.ts >= since,
            ).scalar() or 0
        finally:
            session.close()
        return int(reads) + int(writes)
    except Exception:
        return None


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    """Replace ``path`` in one step, keeping its permissions and any symlink.

    ``~/.claude.json`` holds sign-in data and is 0600; a plain temp file would
    come out readable by everybody.
    """
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = target.stat().st_mode & 0o777 if target.exists() else 0o600
    tmp = target.with_name(f"{target.name}.memee-{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, target)


def _drop_dead_entry(path: Path, key: str) -> None:
    """Remove the server entry older versions wrote where nobody reads it."""
    try:
        data = _read_json(path)
        servers = data.get(key)
        if not isinstance(servers, dict) or "memee" not in servers:
            return
        servers.pop("memee")
        if not servers:
            data.pop(key)
        _write_json(path, data)
    except (OSError, ValueError):
        pass


def detect_ai_tools() -> list[dict]:
    """Scan system for installed AI tools and their MCP config status."""
    from memee.hooks_config import MEMEE_MARK

    results = []

    for tool in AI_TOOLS:
        detected = tool["detect_path"].exists()
        configured = False
        config_exists = False
        hooks_configured = False

        if detected and tool.get("config_path"):
            config_path = tool["config_path"]
            mcp_path = tool.get("mcp_path") or config_path
            if config_path.exists() or mcp_path.exists():
                config_exists = True
                try:
                    config = _read_json(config_path)
                    servers = (
                        config if mcp_path == config_path else _read_json(mcp_path)
                    ).get(tool["config_key"]) or {}
                    configured = "memee" in servers
                    # A stale bare ``command: "memee"`` from an older doctor run
                    # is present but UNLAUNCHABLE for a client that doesn't have
                    # memee on its PATH (a `pip install -e` venv). If we'd write
                    # an absolute path now, flag the entry for a rewrite rather
                    # than reporting a false "configured" that silently fails.
                    if configured:
                        from memee.doctor_clients import resolve_memee_command

                        stored = (servers.get("memee") or {}).get("command")
                        desired = resolve_memee_command()
                        if (stored == "memee" and desired != "memee"):
                            configured = False
                    # Detect Memee-owned hooks by walking the (event → blocks
                    # → hooks) tree looking for our marker. We don't depend on
                    # the exact command string so it survives version bumps.
                    if tool.get("supports_hooks"):
                        for blocks in (config.get("hooks") or {}).values():
                            if not isinstance(blocks, list):
                                continue
                            for block in blocks:
                                if not isinstance(block, dict):
                                    continue
                                for entry in block.get("hooks") or []:
                                    if (
                                        isinstance(entry, dict)
                                        and entry.get(MEMEE_MARK) is True
                                    ):
                                        hooks_configured = True
                                        break
                                if hooks_configured:
                                    break
                            if hooks_configured:
                                break
                except (json.JSONDecodeError, KeyError):
                    pass

        results.append({
            "id": tool["id"],
            "name": tool["name"],
            "detected": detected,
            "config_exists": config_exists,
            "configured": configured,
            "config_path": str(tool.get("mcp_path") or tool.get("config_path", "")),
            "can_auto_fix": detected and not configured,
            "supports_hooks": tool.get("supports_hooks", False),
            "hooks_configured": hooks_configured,
        })

    # Extended clients (Codex CLI, Gemini CLI, Continue, Zed, VS Code).
    # Same row shape, plus ``reason`` / ``manual_hint`` for the cases where
    # writing the file automatically would lose the user's comments or
    # duplicate a YAML key. A failure here must never take doctor down.
    try:
        from memee.doctor_clients import detect_clients
        results.extend(detect_clients())
    except Exception:
        pass

    # CLI tools
    for tool in CLI_TOOLS:
        detected = shutil.which(tool["detect_cmd"]) is not None
        results.append({
            "id": tool["id"],
            "name": tool["name"],
            "detected": detected,
            "configured": detected,  # CLI tools are "configured" if present
            "config_path": "",
            "can_auto_fix": False,
            "note": tool.get("note", ""),
        })

    return results


def configure_tool(tool_id: str) -> bool:
    """Write MCP configuration for a specific AI tool.

    Safety rails:
    - On JSONDecodeError we MUST NOT overwrite: the existing file may hold
      hooks/permissions/env/enabledPlugins the user still needs. We back the
      broken file up to ``settings.json.bak.<timestamp>`` and raise — the
      user fixes the syntax and reruns.
    - Writes are atomic: tmp file + os.replace so Ctrl-C mid-write can't
      leave the original truncated.
    """
    tool_def = next((t for t in AI_TOOLS if t["id"] == tool_id), None)
    if not tool_def:
        # Extended registry: TOML / YAML / non-``mcpServers`` JSON clients
        # have their own writers. They report *why* they declined rather
        # than a bare False, but this function's contract is boolean — the
        # reason surfaces through ``detect_clients()[…]["reason"]``.
        from memee.doctor_clients import CLIENT_IDS, configure_client

        if tool_id in CLIENT_IDS:
            result = configure_client(tool_id)
            return bool(result["ok"] and result["wrote"])
        return False

    config_path = tool_def.get("mcp_path") or tool_def["config_path"]
    config_key = tool_def["config_key"]
    # Resolve "memee" to an absolute path so a client launched from another
    # directory (Codex/Cursor/…) with a bare PATH still finds it — a `pip
    # install -e` venv binary is not globally on PATH. Deep-copy the static
    # entry first so we never mutate the module-level AI_TOOLS dict.
    import copy as _copy

    from memee.doctor_clients import resolve_memee_command

    mcp_entry = _copy.deepcopy(tool_def["mcp_entry"])
    for _srv in mcp_entry.values():
        if isinstance(_srv, dict) and _srv.get("command") == "memee":
            _srv["command"] = resolve_memee_command()

    # Read existing config or create new
    config = {}
    if config_path.exists():
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = config_path.with_suffix(
                config_path.suffix + f".bak.{ts}"
            )
            # COPY, don't move: leave the user's file exactly where their tool
            # expects it. Moving it aside meant a hand-edited settings.json (a
            # trailing comma, a // comment) vanished from the live path and the
            # tool started with no config until the user restored the .bak by
            # hand. We refuse to clobber invalid JSON, but we must not remove it.
            import shutil
            try:
                shutil.copy2(config_path, backup_path)
            except OSError:
                pass
            print(
                f"  {C.BYELLOW}!{C.RESET} {config_path.name} has invalid JSON — "
                f"left untouched (copy at {backup_path.name}). Fix the syntax "
                f"and rerun to configure it."
            )
            raise RuntimeError(
                f"{config_path} has invalid JSON (left in place; copy at "
                f"{backup_path}). Fix the syntax and rerun."
            ) from e

    # Add memee to mcpServers
    if not isinstance(config.get(config_key), dict):
        config[config_key] = {}
    config[config_key].update(mcp_entry)

    # Write back atomically: tmp + os.replace. Ctrl-C mid-write can't corrupt
    # the user's existing settings.json.
    _write_json(config_path, config)
    if config_path != tool_def["config_path"]:
        _drop_dead_entry(tool_def["config_path"], config_key)
    return True


def configure_all_detected() -> list[dict]:
    """Auto-configure all detected but unconfigured tools."""
    tools = detect_ai_tools()
    configured = []

    for tool in tools:
        if tool.get("can_auto_fix") and not tool["configured"]:
            try:
                success = configure_tool(tool["id"])
            except RuntimeError:
                # configure_tool bails out on invalid JSON — don't crash the
                # whole auto-configure pass; the user saw the warning/backup
                # message already. Skip and move on.
                continue
            if success:
                tool["configured"] = True
                configured.append(tool)

    return configured


def install_agent_instructions_all(*, dry_run: bool = False) -> list[dict]:
    """Write the "use Memee" standing instructions into every DETECTED client
    that reads such a file (e.g. Codex ``AGENTS.md``).

    This is what makes a hookless client actually USE the memory rather than
    just having the tools available. Safe + idempotent: a marker-fenced block
    that never touches the user's own prose. Returns one result per client that
    had a target and changed (or would change, in dry-run)."""
    from memee.agent_instructions import install_for_client, instruction_targets

    targets = instruction_targets()
    out: list[dict] = []
    for tool in detect_ai_tools():
        if not tool.get("detected") or tool["id"] not in targets:
            continue
        res = install_for_client(tool["id"], dry_run=dry_run)
        if res is not None:
            res["name"] = tool["name"]
            out.append(res)
    return out


def install_persona_all(
    *, dry_run: bool = False, token_budget: int | None = None,
) -> list[dict]:
    """Deliver the PERSONA to every detected client and local harness.

    The persona export (``memee persona export``) only helps when someone
    remembers to paste it. This is the delivery half: the same document, budget-
    capped for a file that is read on every turn, written as its own
    marker-fenced block into each agent's instruction file — and into the local
    harnesses (Osaurus' default-agent systemPrompt) that a cloud-only client
    registry never sees.

    Harnesses with no safe file surface come back with ``action="mcp-only"`` and
    the note that names ``memee://persona`` as their path. That is a receipt,
    not a failure: the persona reaches them over MCP.

    Skipped entirely when the persona has nothing to say yet (fresh install, no
    profile, no canon) — writing an empty identity into five files is noise.
    """
    from memee.agent_instructions import (
        detect_local_harnesses,
        install_persona_for_client,
        install_persona_for_harness,
        instruction_targets,
        persona_is_empty,
        render_persona,
    )

    try:
        persona_text = render_persona(token_budget=token_budget)
    except Exception:
        return []
    if persona_is_empty(persona_text):
        return []

    targets = instruction_targets()
    out: list[dict] = []
    for tool in detect_ai_tools():
        if not tool.get("detected") or tool["id"] not in targets:
            continue
        res = install_persona_for_client(
            tool["id"], persona_text, dry_run=dry_run
        )
        if res is not None:
            res["name"] = tool["name"]
            out.append(res)

    for row in detect_local_harnesses():
        if not row["detected"]:
            continue
        if row["kind"] == "json_prompt" and not row["can_auto_fix"]:
            continue
        res = install_persona_for_harness(
            row["id"], persona_text, dry_run=dry_run
        )
        if res is not None:
            out.append(res)
    return out


def install_hooks_for(tool_id: str, *, dry_run: bool = False) -> dict | None:
    """Install Memee hooks into the named tool's settings.json.

    Returns the result dict from ``hooks_config.install_hooks_for_tool`` or
    None if the tool doesn't support hooks (Cursor, Windsurf, Claude Desktop
    today). The caller renders the dict to the user.
    """
    from memee.hooks_config import install_hooks_for_tool

    tool_def = next((t for t in AI_TOOLS if t["id"] == tool_id), None)
    if not tool_def or not tool_def.get("supports_hooks"):
        return None
    return install_hooks_for_tool(tool_def["config_path"], dry_run=dry_run)


def uninstall_hooks_for(tool_id: str, *, dry_run: bool = False) -> dict | None:
    """Remove Memee hooks from the named tool's settings.json."""
    from memee.hooks_config import uninstall_hooks_for_tool

    tool_def = next((t for t in AI_TOOLS if t["id"] == tool_id), None)
    if not tool_def or not tool_def.get("supports_hooks"):
        return None
    return uninstall_hooks_for_tool(tool_def["config_path"], dry_run=dry_run)


def _hook_job(command: str) -> str:
    """What a Memee hook command does: ``brief``, ``learn --auto``, …"""
    if "memee-hook-brief" in command:
        return "brief"
    words = command.split()
    for i, word in enumerate(words):
        if word.strip("'\"").rsplit("/", 1)[-1] == "memee" and i + 1 < len(words):
            job = words[i + 1]
            if job == "learn":
                job += next((f" {w}" for w in words[i + 2:] if w.startswith("--")), "")
            return job
    return command


def detect_duplicate_memee_hooks() -> list[dict]:
    """Find tools whose settings.json has duplicate Memee hook entries.

    v2.4.7: users who installed Memee before the ``_memee: true`` marker
    existed (pre-v2.0.1) have *unmarked* Memee hook commands sitting in
    their settings.json. Every subsequent ``memee setup`` added a fresh
    marker'd entry alongside the unmarked one, so each hook event fired
    the Memee command twice. The strengthened ``_is_memee_entry``
    heuristic (which now matches by command shape, not just marker) makes
    the cleanup itself a no-op merge — but we still want to surface the
    condition in ``memee doctor`` output so the user knows their two
    "UserPromptSubmit hook success" lines per turn aren't normal.

    Returns a list of ``{tool, tool_id, path, events, total_extra}``
    dicts, one per affected tool. Empty list = no duplicates anywhere.
    """
    from memee.hooks_config import _is_memee_entry, read_settings

    findings: list[dict] = []
    for tool in AI_TOOLS:
        if not tool.get("supports_hooks"):
            continue
        config_path = tool["config_path"]
        if not config_path.exists():
            continue
        try:
            cfg, _ = read_settings(config_path)
        except ValueError:
            # Bad JSON — install_hooks_for_tool already handles the
            # backup; not our job to double-warn here.
            continue
        hooks_root = cfg.get("hooks")
        if not isinstance(hooks_root, dict):
            continue

        events_with_dupes: dict[str, int] = {}
        for event, blocks in hooks_root.items():
            if not isinstance(blocks, list):
                continue
            jobs: dict[str, int] = {}
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                inner = block.get("hooks", [])
                if not isinstance(inner, list):
                    continue
                for entry in inner:
                    if _is_memee_entry(entry):
                        job = _hook_job(entry.get("command") or "")
                        jobs[job] = jobs.get(job, 0) + 1
            # Two different jobs on one event (a brief and a catch-up) are
            # not a duplicate; the same job twice is.
            extra = sum(n - 1 for n in jobs.values())
            if extra:
                events_with_dupes[event] = extra + 1

        if events_with_dupes:
            total_extra = sum(c - 1 for c in events_with_dupes.values())
            findings.append({
                "tool": tool["name"],
                "tool_id": tool["id"],
                "path": str(config_path),
                "events": events_with_dupes,
                "total_extra": total_extra,
            })
    return findings


def install_hooks_all(*, dry_run: bool = False) -> list[dict]:
    """Install hooks for every detected tool that supports them.

    Returns a list of result dicts (one per tool that supports hooks) with
    a ``tool`` key added so the caller can label them.
    """
    results = []
    for tool in detect_ai_tools():
        if not tool.get("supports_hooks") or not tool["detected"]:
            continue
        res = install_hooks_for(tool["id"], dry_run=dry_run)
        if res is None:
            continue
        res["tool"] = tool["name"]
        res["tool_id"] = tool["id"]
        results.append(res)
    return results


def uninstall_hooks_all(*, dry_run: bool = False) -> list[dict]:
    """Remove Memee hooks from every detected tool that supports them."""
    results = []
    for tool in detect_ai_tools():
        if not tool.get("supports_hooks") or not tool["detected"]:
            continue
        res = uninstall_hooks_for(tool["id"], dry_run=dry_run)
        if res is None:
            continue
        res["tool"] = tool["name"]
        res["tool_id"] = tool["id"]
        results.append(res)
    return results


def run_smoke_probe() -> dict:
    """End-to-end probe: record → search → brief → delete.

    v2.2.5 addition. The autoresearch on adoption friction showed four
    competitor tools (Mem0, Letta, Cognee) ship with "command not found"
    / "config not where expected" / FTS5-missing failures that only
    surface on first real use. ``memee doctor`` previously checked
    config files and tool detection but never *exercised* the pipeline.
    This probe writes one temp memory tagged ``__smoke__``, searches for
    it via the hybrid retriever, asks the router for a briefing, and
    deletes the trace. Each step is fenced; a failure returns the
    failing step's name and error so a new user sees the real problem
    instead of a green report that lies.

    Returns a dict with::

        {
          "ok": bool,
          "steps": [{"name": str, "ok": bool, "ms": float, "error": str|None}],
          "elapsed_ms": float,
        }

    Side effects: writes one Memory row and removes it. On failure mid-
    pipeline the row is best-effort cleaned up; if cleanup itself fails
    the row is tagged ``__smoke__`` so a follow-up
    ``memee dedup --semantic`` or manual delete is straightforward.
    """
    import time
    from datetime import datetime, timezone

    started = time.perf_counter()
    steps: list[dict] = []
    mem_id: str | None = None
    session = None
    # Unique smoke tag so concurrent doctors / test runs don't collide.
    tag = f"__smoke__{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}"

    def _ms_since(t0: float) -> float:
        return round((time.perf_counter() - t0) * 1000, 1)

    # ── Step 1: open session ──
    t0 = time.perf_counter()
    try:
        from memee.storage.database import get_session, init_db
        session = get_session(init_db())
        steps.append({"name": "open_db", "ok": True, "ms": _ms_since(t0), "error": None})
    except Exception as e:
        steps.append({"name": "open_db", "ok": False, "ms": _ms_since(t0), "error": str(e)})
        return {"ok": False, "steps": steps, "elapsed_ms": _ms_since(started)}

    try:
        # ── Step 2: record a temp memory ──
        t0 = time.perf_counter()
        try:
            from memee.storage.models import Memory, MemoryType, MaturityLevel
            mem = Memory(
                type=MemoryType.PATTERN.value,
                title=f"doctor smoke probe ({tag})",
                content=(
                    "Synthetic memory inserted by `memee doctor --smoke` to "
                    "exercise the write → search → brief pipeline end to end. "
                    "Deleted immediately after the probe completes."
                ),
                tags=[tag, "__smoke__"],
                maturity=MaturityLevel.HYPOTHESIS.value,
                confidence_score=0.5,
                source_type="human",
            )
            session.add(mem)
            session.commit()
            mem_id = mem.id
            steps.append({"name": "record", "ok": True, "ms": _ms_since(t0), "error": None})
        except Exception as e:
            steps.append({"name": "record", "ok": False, "ms": _ms_since(t0), "error": str(e)})
            return {"ok": False, "steps": steps, "elapsed_ms": _ms_since(started)}

        # ── Step 3: search for it via the hybrid retriever ──
        t0 = time.perf_counter()
        try:
            from memee.engine.search import search_memories
            hits = search_memories(session, "doctor smoke probe", limit=5)
            found = any(r["memory"].id == mem_id for r in hits)
            if not found:
                # FTS5 / embeddings could be broken even when the row exists.
                steps.append({
                    "name": "search",
                    "ok": False,
                    "ms": _ms_since(t0),
                    "error": "probe row written but not returned by search_memories",
                })
                return {"ok": False, "steps": steps, "elapsed_ms": _ms_since(started)}
            steps.append({"name": "search", "ok": True, "ms": _ms_since(t0), "error": None})
        except Exception as e:
            steps.append({"name": "search", "ok": False, "ms": _ms_since(t0), "error": str(e)})
            return {"ok": False, "steps": steps, "elapsed_ms": _ms_since(started)}

        # ── Step 4: ask the router for a briefing ──
        t0 = time.perf_counter()
        try:
            from memee.engine.router import smart_briefing
            brief = smart_briefing(session, task="doctor smoke probe", token_budget=200,
                                   select="off")
            if not brief or not isinstance(brief, str):
                steps.append({
                    "name": "brief",
                    "ok": False,
                    "ms": _ms_since(t0),
                    "error": "smart_briefing returned empty result",
                })
                return {"ok": False, "steps": steps, "elapsed_ms": _ms_since(started)}
            steps.append({"name": "brief", "ok": True, "ms": _ms_since(t0), "error": None})
        except Exception as e:
            steps.append({"name": "brief", "ok": False, "ms": _ms_since(t0), "error": str(e)})
            return {"ok": False, "steps": steps, "elapsed_ms": _ms_since(started)}

        return {"ok": True, "steps": steps, "elapsed_ms": _ms_since(started)}

    finally:
        # ── Always-run: clean up the probe row ──
        if session is not None and mem_id is not None:
            try:
                from memee.storage.models import Memory
                probe = session.get(Memory, mem_id)
                if probe is not None:
                    session.delete(probe)
                    session.commit()
            except Exception:
                # Best-effort: tag stays as __smoke__ so an operator can
                # spot the leak via `memee search __smoke__` if it ever
                # happens. We do NOT raise here — the probe result is what
                # the user actually wants to see.
                pass
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def get_dep_manifest() -> dict:
    """Snapshot the runtime dependencies Memee actually uses (v2.2.5).

    Competitor memory tools require Neo4j / Postgres / Chroma / external
    LLM with structured output (see autoresearch — Graphiti's Neo4j
    requirement, Letta's Chroma DuplicateIDError class, Mem0's
    OpenAI-structured-output dependency). Memee runs on stdlib SQLite +
    FTS5 + an optional local embedding model. The manifest is a one-shot
    state describer so the doctor report can show the contrast — not a
    runtime check that gates anything.

    Returns::

        {
          "sqlite":       {"present": True, "version": "3.45.0"},
          "fts5":         {"present": True, "note": "stdlib"},
          "numpy":        {"present": True, "version": "...", "optional": True},
          "embeddings":   {"present": True, "version": "...", "optional": True, "note": "Qwen3-Embedding-0.6B @256 (config-driven), local"},
          "reranker":     {"present": False, "optional": True, "note": "cross-encoder, opt-in"},
        }

    Anything optional that's missing is fine — Memee degrades gracefully.
    The manifest only marks ``present: False`` for *required* deps that
    couldn't load, which is the case doctor wants to surface loudly.
    """
    manifest: dict[str, dict] = {}

    # ── SQLite (required) ──
    try:
        import sqlite3
        manifest["sqlite"] = {
            "present": True,
            "version": sqlite3.sqlite_version,
            "optional": False,
        }
    except Exception as e:
        manifest["sqlite"] = {
            "present": False,
            "error": str(e),
            "optional": False,
        }

    # ── FTS5 (required, stdlib but a build-time choice) ──
    try:
        import sqlite3
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE _t USING fts5(x)")
            manifest["fts5"] = {"present": True, "note": "stdlib", "optional": False}
        finally:
            conn.close()
    except Exception as e:
        manifest["fts5"] = {"present": False, "error": str(e), "optional": False}

    # ── numpy (used by semantic-dedup pass and cosine paths) ──
    try:
        import numpy as _np
        manifest["numpy"] = {
            "present": True,
            "version": _np.__version__,
            "optional": True,
        }
    except Exception:
        manifest["numpy"] = {"present": False, "optional": True}

    # ── sentence-transformers (optional; gives vector search) ──
    try:
        import sentence_transformers as _st
        manifest["embeddings"] = {
            "present": True,
            "version": getattr(_st, "__version__", "unknown"),
            "optional": True,
            "note": "Qwen3-Embedding-0.6B @256 (config-driven), local, no API keys",
        }
    except Exception:
        manifest["embeddings"] = {
            "present": False,
            "optional": True,
            "note": "vector search falls back to BM25",
        }

    # ── Reranker (cross-encoder, opt-in) ──
    try:
        from memee.engine.reranker import rerank_status
        rs = rerank_status()
        manifest["reranker"] = {
            "present": bool(rs.get("enabled")),
            "optional": True,
            "note": rs.get("status") or "cross-encoder, opt-in",
        }
    except Exception:
        manifest["reranker"] = {
            "present": False,
            "optional": True,
            "note": "cross-encoder, opt-in",
        }

    return manifest


def get_rerank_health() -> dict:
    """Snapshot whether the cross-encoder reranker will fire on next search.

    Wrapper around ``reranker.rerank_status`` so the report layer can stay
    free of engine imports — and so a reranker import failure (e.g. an
    older install where the module hasn't shipped yet) degrades gracefully
    instead of breaking ``memee doctor``.
    """
    try:
        from memee.engine.reranker import rerank_status
        return rerank_status()
    except Exception as e:
        return {"error": str(e), "enabled": False}


def get_schedule_health() -> dict:
    """Is the nightly ``memee dream`` pass actually scheduled?

    Doctor used to count stale hypotheses and suggest "run memee dream",
    which puts the work back on the human every night. The real question
    is whether a scheduler runs it, so that is what we probe. Degrades to
    ``{"error": ...}`` rather than breaking the report.
    """
    try:
        from memee.scheduling import dream_schedule_status, last_dream_result
        return {**dream_schedule_status(), "last": last_dream_result()}
    except Exception as e:
        return {"error": str(e), "installed": False, "supported": False}


def get_connector_health() -> dict:
    """Is the remote connector (Claude / ChatGPT app path) set up?

    Wraps :func:`memee.connector.connector_status` so the report layer
    stays free of connector imports and a probe failure degrades to
    ``{"error": ...}`` instead of breaking ``memee doctor``. Answers the
    three questions the audit cared about: is the server LaunchAgent
    loaded, is the Tailscale Funnel open, has anyone actually authorized.
    """
    try:
        from memee.connector import connector_status
        return connector_status()
    except Exception as e:
        return {"error": str(e), "installed": False, "supported": False}


def get_permission_health() -> dict:
    """File-permission and guard hygiene (:mod:`memee.perms`): secret-bearing
    LaunchAgent plists wider than 0600, path-secret still on next to OAuth,
    logs / credential files under ``~/.memee`` readable by others.

    Read-only — doctor reports, it never chmods. Messages carry file names,
    key names and modes only, never a secret value.
    """
    try:
        from memee.perms import scan_permission_issues
        return {"issues": scan_permission_issues()}
    except Exception as e:  # never break doctor over a probe
        return {"issues": [], "error": str(e)}


def get_db_health() -> dict:
    """Check database health."""
    from memee import config
    from memee.storage.models import Memory

    db_path = config.settings.db_path
    result = {
        "exists": db_path.exists(),
        "path": str(db_path),
        "size_mb": 0,
        "memories": 0,
        "embedded": 0,
        "fts_healthy": False,
    }

    if not db_path.exists():
        return result

    result["size_mb"] = round(db_path.stat().st_size / 1024 / 1024, 1)

    try:
        from memee.storage.database import get_session, init_db
        session = get_session(init_db())
        from sqlalchemy import func, text

        result["memories"] = session.query(func.count(Memory.id)).scalar() or 0
        result["embedded"] = session.query(func.count(Memory.id)).filter(
            Memory.embedding.isnot(None)
        ).scalar() or 0

        # Test FTS
        try:
            session.execute(text("SELECT count(*) FROM memories_fts"))
            result["fts_healthy"] = True
        except Exception:
            pass

        session.close()
    except Exception:
        pass

    return result


def get_knowledge_health() -> dict:
    """Check knowledge maturity and health."""
    try:
        from memee.storage.database import get_session, init_db
        from memee.storage.models import Memory, MaturityLevel, MemoryConnection
        from sqlalchemy import func

        session = get_session(init_db())
        total = session.query(func.count(Memory.id)).scalar() or 0
        if total == 0:
            session.close()
            return {"empty": True}

        canon = session.query(func.count(Memory.id)).filter(
            Memory.maturity == MaturityLevel.CANON.value).scalar()
        validated = session.query(func.count(Memory.id)).filter(
            Memory.maturity == MaturityLevel.VALIDATED.value).scalar()
        stale = session.query(func.count(Memory.id)).filter(
            Memory.maturity == MaturityLevel.HYPOTHESIS.value,
            Memory.validation_count == 0,
        ).scalar()
        connections = session.query(func.count(MemoryConnection.source_id)).scalar()
        avg_conf = session.query(func.avg(Memory.confidence_score)).scalar() or 0

        session.close()
        return {
            "total": total,
            "canon": canon,
            "validated": validated,
            "stale_hypotheses": stale,
            "connections": connections,
            "avg_confidence": round(avg_conf, 3),
        }
    except Exception:
        return {"error": True}


def run_doctor(
    auto_fix: bool = True,
    install_hooks: bool = True,
    uninstall_hooks: bool = False,
    dry_run: bool = False,
    skip_install_fix: bool = False,
    fix_schedule: bool = False,
) -> dict:
    """Run full health check and return results.

    Args:
        auto_fix: when True, fix MCP misconfigurations.
        install_hooks: when True (default), also install Memee hooks into
            tools that support them (currently Claude Code only). Pass False
            with ``--no-hooks`` to wire only MCP.
        uninstall_hooks: when True, strip Memee hooks. Mutually exclusive
            with ``install_hooks`` — if both are set, uninstall wins (it's
            the more conservative action — the user explicitly asked).
        dry_run: when True, no files are written. Doctor reports what it
            *would* change so the user can preview before committing.
        skip_install_fix: when True, never run the destructive multi-install
            uninstall even if ``auto_fix`` is on. The CLI sets this when the
            user declines the interactive prompt or passes
            ``--ignore-multi-install``. The detection itself still runs so
            the report shows the warning.
        fix_schedule: when True, install the nightly ``memee dream``
            schedule if it is missing. Off by default and *not* covered by
            ``auto_fix``: writing a LaunchAgent / crontab entry is a
            standing change to the user's machine, not a config repair, so
            it stays behind an explicit opt-in (``--fix-schedule``).
    """
    from memee.agent_instructions import detect_local_harnesses

    results = {
        "tools": detect_ai_tools(),
        # Local model runners (Osaurus, oMLX, Ollama). Reported always, not
        # only under --fix: a harness with no file surface still has a path to
        # the memory (``memee://persona`` over MCP), and the user can only take
        # it if doctor says so.
        "local_harnesses": detect_local_harnesses(),
        "database": get_db_health(),
        "knowledge": get_knowledge_health(),
        "rerank": get_rerank_health(),
        "schedule": get_schedule_health(),
        "connector": get_connector_health(),
        "permissions": get_permission_health(),
        "installs": get_install_health(),
        "update": _update_status_for_report(),
        "issues": [],
        "fixed": [],
        "hooks": [],
        "dry_run": dry_run,
    }

    # Multi-install: warn always, auto-fix when safe. "Safe" = pip-managed
    # active install, no reverse deps, and a newer shadowed binary on PATH
    # to fall back to. Anything else falls through to the manual fix block.
    if results["installs"]["multi"]:
        installs = results["installs"]["installs"]
        active = installs[0]
        shadowed = installs[1:]
        results["issues"].append(
            {
                "type": "multi_install",
                "message": (
                    f"{results['installs']['count']} memee binaries on PATH "
                    f"(mismatch will cause command-not-found errors)"
                ),
            }
        )
        ok, reason = _can_safely_remove(active, shadowed)
        results["installs"]["fix_safe"] = ok
        results["installs"]["fix_reason"] = reason
        if auto_fix and ok and not skip_install_fix:
            outcome = _uninstall_active(active, dry_run=dry_run)
            results["installs"]["fix_outcome"] = outcome
            # Only mark "fixed" on a real, successful uninstall — dry-run
            # records intent but the broken state is still on disk.
            if outcome["ok"] and not outcome.get("dry_run"):
                results["fixed"].append("multi_install")
                # Drop the multi_install issue so the report says "FIXED"
                # cleanly rather than listing a now-resolved problem.
                results["issues"] = [
                    i for i in results["issues"]
                    if i.get("type") != "multi_install"
                ]
                # Invalidate the PATH scan cache: a follow-up `memee doctor`
                # in the same process would otherwise still see two installs.
                global _MEMEE_INSTALL_CACHE
                _MEMEE_INSTALL_CACHE = None

    # Check for issues
    for tool in results["tools"]:
        if tool["detected"] and not tool["configured"] and tool.get("can_auto_fix"):
            results["issues"].append({
                "type": "tool_not_configured",
                "tool": tool["name"],
                "tool_id": tool["id"],
                "message": f"{tool['name']} is installed but Memee is not configured",
            })
        elif tool["detected"] and not tool["configured"] and tool.get("manual_hint"):
            # Detected, unconfigured, and doctor refused to write it. Still an
            # issue — otherwise the report would end in "ALL HEALTHY" while a
            # client sits there unwired.
            results["issues"].append({
                "type": "tool_manual_config",
                "tool": tool["name"],
                "tool_id": tool["id"],
                "message": (
                    f"{tool['name']} needs a manual MCP entry: "
                    f"{tool.get('reason') or 'see the snippet above'}"
                ),
            })

    for perm in (results.get("permissions") or {}).get("issues", []):
        results["issues"].append({
            "type": perm["type"],
            "path": perm.get("path", ""),
            "message": perm["message"],
        })

    db = results["database"]
    if not db["exists"]:
        results["issues"].append({
            "type": "no_database",
            "message": "Database not found. Run: memee init",
        })
    elif db["memories"] > 0 and db["embedded"] < db["memories"]:
        missing = db["memories"] - db["embedded"]
        # Without the model `memee embed` can do nothing, and word search is
        # the plain install's normal state, not an issue.
        if importlib.util.find_spec("sentence_transformers") is not None:
            results["issues"].append({
                "type": "missing_embeddings",
                "message": f"{missing} memories without embeddings. Run: memee embed",
            })

    # Scheduling: the dream/aging engines only pay off when something
    # runs them. Before v2.4.19 doctor reported the symptom (stale
    # hypotheses) and told the user to run a command by hand every night.
    # Now the symptom is attributed to its cause — a missing schedule —
    # and the fix is one command, optionally applied by --fix-schedule.
    sched = results.get("schedule") or {}
    scheduled = bool(sched.get("installed"))
    if (
        fix_schedule
        and not scheduled
        and sched.get("supported")
        and not dry_run
    ):
        try:
            from memee.scheduling import install_dream_schedule
            outcome = install_dream_schedule()
        except Exception as e:
            outcome = {"ok": False, "message": str(e)}
        results["schedule"]["fix_outcome"] = outcome
        if outcome.get("ok"):
            results["fixed"].append("dream_schedule")
            results["schedule"]["installed"] = True
            results["schedule"]["schedule"] = outcome.get("schedule", "")
            scheduled = True

    kh = results["knowledge"]
    if not kh.get("empty") and not kh.get("error"):
        if kh.get("stale_hypotheses", 0) > 10 and not scheduled:
            results["issues"].append({
                "type": "dream_not_scheduled",
                "message": (
                    f"{kh['stale_hypotheses']} unvalidated hypotheses and no "
                    f"nightly dream scheduled. Fix: memee dream-schedule install"
                    + ("" if sched.get("supported") else
                       " (unsupported platform — run `memee dream` manually)")
                ),
            })

    # Auto-fix tool configs if requested
    if auto_fix and not dry_run:
        for issue in results["issues"]:
            if issue["type"] == "tool_not_configured":
                try:
                    success = configure_tool(issue["tool_id"])
                except RuntimeError as e:
                    # Invalid JSON → configure_tool already backed up + warned.
                    # Attach the issue so the caller can display it.
                    issue["message"] = f"{issue['message']}: {e}"
                    continue
                if success:
                    results["fixed"].append(issue["tool"])

        # Zombie research-experiment sweep was removed with the research
        # engine (v2.0.0). The whole experiment tracker is gone, no zombies.

    # Duplicate Memee hooks (v2.4.7): scan settings.json across detected
    # hook-supporting tools. If we find more than one Memee-shaped command
    # under any event, the user's hooks fire 2x per event. The fix is
    # ``memee setup`` (or ``memee doctor --fix-hooks``) — both run
    # merge_hooks, which now recognises the unmarked pre-v2.0.1 entries
    # and collapses them.
    dup_hooks = detect_duplicate_memee_hooks()
    if dup_hooks:
        results["dup_hooks"] = dup_hooks
        for finding in dup_hooks:
            results["issues"].append({
                "type": "duplicate_hooks",
                "tool": finding["tool"],
                "tool_id": finding["tool_id"],
                "message": (
                    f"{finding['tool']}: {finding['total_extra']} "
                    f"unmarked Memee hook entries shadow marked ones "
                    f"(fires 2x per event). "
                    f"Fix: memee doctor --fix-hooks"
                ),
            })

    # Hook layer: this is what makes Memee fully automatic. We only act on
    # tools that report ``supports_hooks=True`` AND are detected. The
    # uninstall path runs first so a "doctor --uninstall-hooks" doesn't
    # accidentally re-install one second later.
    if uninstall_hooks:
        results["hooks"] = uninstall_hooks_all(dry_run=dry_run)
    elif install_hooks:
        # Re-detect after MCP fixes so "claude_code" appears configured
        # before we lay hooks on top. Same data structure either way.
        results["hooks"] = install_hooks_all(dry_run=dry_run)

    # Standing "use Memee" instructions for hookless clients (Codex AGENTS.md, …)
    # — the lever that turns "tools available" into "tools actually used". Safe,
    # idempotent, marker-fenced; honours auto_fix/dry_run. Not on the uninstall
    # path (that's a teardown, not a wiring pass).
    if auto_fix and not uninstall_hooks:
        try:
            results["agent_instructions"] = install_agent_instructions_all(
                dry_run=dry_run
            )
        except Exception:
            results["agent_instructions"] = []
        # …and the persona: who the user IS, so a fresh agent (a local model
        # especially) starts the first turn already knowing them. Same marker
        # discipline, its own marker pair, budget-capped for a per-turn file.
        try:
            results["persona"] = install_persona_all(dry_run=dry_run)
        except Exception:
            results["persona"] = []

    return results


def print_installations_section(install_health: dict) -> None:
    """Print the ``Installations:`` block.

    Single-install (or all-symlinks-to-one) → green check, one line.
    Multi-install → yellow warning + table + fix block tailored to the
    *active* (PATH-first) install's kind.
    """
    installs = install_health.get("installs") or []
    if not installs:
        # No memee on PATH at all — extreme edge case (running from source
        # via ``python -m memee.cli`` only). Stay quiet rather than alarm.
        return

    print(f"\n  {C.BOLD}Installations:{C.RESET}")

    if len(installs) == 1:
        sole = installs[0]
        version = sole.get("version") or "?"
        kind = _install_kind_label(sole["install_kind"])
        print(
            f"    {C.GREEN}✓{C.RESET} memee {version} ({kind})  "
            f"{C.DIM}{sole['path']}{C.RESET}"
        )
        return

    # Multi-install — first PATH entry wins, the rest are shadowed.
    active = installs[0]
    shadowed = installs[1:]
    outcome = install_health.get("fix_outcome")
    fixed_ok = bool(outcome and outcome.get("ok") and not outcome.get("dry_run"))
    would_fix = bool(outcome and outcome.get("dry_run"))

    if fixed_ok:
        banner = f"{C.GREEN}✓{C.RESET}"
        note = (
            f"{C.DIM}(removed the shadowing install — "
            f"open a new shell or run `hash -r` to refresh PATH){C.RESET}"
        )
    elif would_fix:
        banner = f"{C.CYAN}~{C.RESET}"
        note = f"{C.DIM}(dry run — would remove the active install){C.RESET}"
    else:
        banner = f"{C.YELLOW}!{C.RESET}"
        note = f"{C.DIM}(mismatch will cause command-not-found errors){C.RESET}"
    print(f"    {banner} {len(installs)} memee binaries on PATH {note}")

    # Compute column widths so the table lines up — but keep it simple,
    # we only have at most a few binaries.
    rows = []
    for i, inst in enumerate(installs):
        version = inst.get("version") or "?"
        kind = _install_kind_label(inst["install_kind"])
        if i == 0:
            if fixed_ok:
                tag = "[removed]"
            elif would_fix:
                tag = "[would remove]"
            else:
                tag = "[active]"
        else:
            tag = "[promoted]" if (fixed_ok and i == 1) else "[shadowed]"
        rows.append((inst["path"], f"v{version}" if not version.startswith("v") else version, kind, tag))

    pad_path = max(len(r[0]) for r in rows)
    pad_ver = max(len(r[1]) for r in rows)
    pad_kind = max(len(r[2]) for r in rows)
    for path, ver, kind, tag in rows:
        if tag in ("[removed]", "[would remove]"):
            tag_color = C.RED
        elif tag in ("[active]", "[promoted]"):
            tag_color = C.GREEN
        else:
            tag_color = C.DIM
        print(
            f"      {path:<{pad_path}}  {ver:<{pad_ver}}  "
            f"{kind:<{pad_kind}}  {tag_color}{tag}{C.RESET}"
        )

    if fixed_ok:
        # Show what pip actually did. Not a wall of text — pip's "Successfully
        # uninstalled memee-X" line is what users want to see. Stay quiet
        # otherwise.
        cmd = " ".join(outcome.get("command") or [])
        print()
        print(f"    {C.BOLD}Fixed:{C.RESET} {C.DIM}{cmd}{C.RESET}")
        for line in (outcome.get("stdout") or "").splitlines():
            line = line.strip()
            if line.startswith("Successfully uninstalled") or line.startswith("Found existing"):
                print(f"      {C.DIM}{line}{C.RESET}")
        return

    if would_fix:
        cmd = " ".join(outcome.get("command") or [])
        print()
        print(f"    {C.BOLD}Would fix:{C.RESET} {C.DIM}{cmd}{C.RESET}")
        return

    # Failure path: outcome exists but ok=False — pip ran and rejected it.
    if outcome and not outcome.get("ok"):
        cmd = " ".join(outcome.get("command") or [])
        print()
        print(f"    {C.BOLD}{C.RED}Auto-fix failed:{C.RESET} {C.DIM}{cmd}{C.RESET}")
        for line in (outcome.get("stderr") or "").splitlines()[-5:]:
            print(f"      {C.DIM}{line}{C.RESET}")
        # Fall through to the manual hint so the user has a path forward.

    # No outcome → either auto-fix wasn't safe, or user declined. Show why,
    # then the manual fix.
    reason = install_health.get("fix_reason") or ""
    if reason:
        print()
        print(f"    {C.DIM}Auto-fix not run: {reason}{C.RESET}")
    print()
    print(f"    {C.BOLD}Fix:{C.RESET}")
    for line in _fix_hint(active, shadowed[0]):
        print(f"      {line}")
    print()
    print(f"    {C.DIM}Then run `memee doctor` again to verify.{C.RESET}")


def print_doctor_report(results: dict):
    """Print formatted doctor report."""
    print(f"\n  {C.BCYAN}━━━ MEMEE HEALTH CHECK ━━━{C.RESET}\n")

    # ── Dependencies (v2.2.5) ──
    #
    # Print this first because for new users it's the most reassuring
    # screen: one line per dep, contrasted against the Neo4j / Postgres /
    # Chroma / OpenAI-structured-output stacks competitors require. The
    # autoresearch flagged this as a top-4 friction in competitor issues.
    manifest = results.get("dep_manifest") or {}
    if manifest:
        print(f"  {C.BOLD}Dependencies:{C.RESET}")
        for name, info in manifest.items():
            present = info.get("present", False)
            optional = info.get("optional", False)
            if present:
                icon = f"{C.GREEN}✓{C.RESET}"
            elif optional:
                # Missing-and-optional is not a failure — Memee degrades.
                icon = f"{C.DIM}-{C.RESET}"
            else:
                icon = f"{C.RED}✗{C.RESET}"
            version = info.get("version")
            note = info.get("note")
            label = name
            details = []
            if version:
                details.append(version)
            if optional:
                details.append("optional")
            if note:
                details.append(note)
            suffix = f" {C.DIM}({', '.join(details)}){C.RESET}" if details else ""
            print(f"    {icon} {label:<12s}{suffix}")
        print()

    # Database
    db = results["database"]
    print(f"  {C.BOLD}Database:{C.RESET}")
    if db["exists"]:
        print(f"    {C.GREEN}✓{C.RESET} {db['path']} ({db['size_mb']} MB, {db['memories']} memories)")
        fts = f"{C.GREEN}✓{C.RESET} healthy" if db["fts_healthy"] else f"{C.RED}✗{C.RESET} broken"
        print(f"    {fts} FTS5 index")
        if db["memories"] > 0:
            emb_pct = db["embedded"] / db["memories"] * 100
            emb_icon = f"{C.GREEN}✓" if emb_pct == 100 else f"{C.YELLOW}!"
            print(f"    {emb_icon}{C.RESET} Embeddings: {db['embedded']}/{db['memories']} ({emb_pct:.0f}%)")
    else:
        print(f"    {C.RED}✗{C.RESET} Not found. Run: memee init")

    # Installations (multi-install detection — v2.0.1)
    print_installations_section(results.get("installs") or {})

    # AI Tools
    print(f"\n  {C.BOLD}AI Tools:{C.RESET}")
    mcp_tool_ids = {t["id"] for t in AI_TOOLS}
    try:
        from memee.doctor_clients import CLIENT_IDS
        mcp_tool_ids |= CLIENT_IDS
    except Exception:
        pass
    any_mcp_detected = False
    for tool in results["tools"]:
        if tool["configured"]:
            icon = f"{C.GREEN}✓{C.RESET}"
            status = "configured"
            if tool.get("note"):
                status = tool["note"]
        elif tool["detected"]:
            icon = f"{C.YELLOW}!{C.RESET}"
            status = f"found but {C.BYELLOW}NOT configured{C.RESET}"
        else:
            icon = f"{C.DIM}-{C.RESET}"
            status = f"{C.DIM}not installed{C.RESET}"

        if tool["detected"] and tool["id"] in mcp_tool_ids:
            any_mcp_detected = True

        # Append hook status for tools that support hooks. We add a small
        # tag so the user can see at a glance whether the loop is wired.
        if tool.get("supports_hooks"):
            if tool.get("hooks_configured"):
                status += f" {C.DIM}+ hooks{C.RESET}"
            elif tool["configured"]:
                status += f" {C.DIM}(no hooks){C.RESET}"
        elif tool["detected"] and tool["id"] in {"cursor", "windsurf", "claude_desktop"}:
            # Be honest about why some tools don't get the full automatic
            # experience: their config file has no harness-level hooks block.
            status += f" {C.DIM}(MCP only — client has no hooks){C.RESET}"
            # …and whether the model there actually uses the connection.
            # Claude Desktop had Memee wired for weeks and called it 0 times:
            # "configured" was true and useless.
            if tool["configured"] and tool["id"] in MCP_ONLY_AGENT_LABELS:
                calls = mcp_activity(MCP_ONLY_AGENT_LABELS[tool["id"]])
                if calls == 0:
                    status += (
                        f" {C.BYELLOW}0 tool calls in 30 d{C.RESET}"
                        f"{C.DIM} — the model there never asks Memee; put the "
                        f"protocol into the app's Preferences / project "
                        f"instructions{C.RESET}"
                    )
                elif calls:
                    status += f" {C.DIM}{calls} tool calls in 30 d{C.RESET}"

        # Extended clients explain themselves when doctor declined to write
        # (comments in the JSON, an existing mcpServers: block, bad syntax).
        if tool.get("reason") and not tool["configured"]:
            status += f" {C.DIM}— {tool['reason']}{C.RESET}"

        config_hint = ""
        if tool.get("config_path") and tool["configured"]:
            config_hint = f"  {C.DIM}{tool['config_path']}{C.RESET}"

        print(f"    {icon} {tool['name']:<18s} {status}{config_hint}")

    # Paste-ready snippets for clients doctor deliberately did not write to,
    # plus the Codex AGENTS.md nudge. This is the whole value of refusing to
    # write: the user still gets a two-second fix, minus the mangled file.
    manual = [t for t in results["tools"] if t.get("manual_hint")]
    if manual:
        print(f"\n  {C.BOLD}Manual setup:{C.RESET}")
        for tool in manual:
            print(f"    {C.YELLOW}!{C.RESET} {tool['name']} — {tool.get('config_path', '')}")
            for line in tool["manual_hint"].rstrip().splitlines():
                print(f"        {C.BCYAN}{line}{C.RESET}")

    # Standing "use Memee" instructions written during run_doctor (a hookless
    # client only USES the memory when a standing instruction tells it to).
    changed = [
        r for r in (results.get("agent_instructions") or [])
        if r.get("action") not in (None, "unchanged")
    ]
    if changed:
        print(f"\n  {C.BOLD}Agent instructions (so they USE the memory):{C.RESET}")
        for r in changed:
            mark = C.DIM + "(dry run) " + C.RESET if not r.get("wrote") else ""
            print(f"    {C.GREEN}✓{C.RESET} {r['name']:<18s} {mark}{r['action']} "
                  f"{C.DIM}{r['path']}{C.RESET}")

    # Local model runners. A local model is the case the persona was built for:
    # a fresh model on your own box that knows nothing about you.
    harnesses = [h for h in (results.get("local_harnesses") or []) if h["detected"]]
    if harnesses:
        print(f"\n  {C.BOLD}Local model runners:{C.RESET}")
        for h in harnesses:
            if h["kind"] == "json_prompt":
                where = h["config_path"] if h["can_auto_fix"] else "(no config yet)"
                print(f"    {C.GREEN}✓{C.RESET} {h['name']:<12s} "
                      f"persona goes in {C.DIM}{where}{C.RESET}")
            else:
                print(f"    {C.YELLOW}!{C.RESET} {h['name']:<12s} "
                      f"MCP only — read {C.BCYAN}memee://persona{C.RESET}")
            if h.get("note"):
                print(f"        {C.DIM}{h['note']}{C.RESET}")

    # The persona — who the user is — delivered to each agent that reads a
    # file, plus a line for every harness whose path is MCP instead.
    persona_rows = [
        r for r in (results.get("persona") or [])
        if r.get("action") not in (None, "unchanged")
    ]
    if persona_rows:
        print(f"\n  {C.BOLD}Persona (so they know WHO you are):{C.RESET}")
        for r in persona_rows:
            name = r.get("name", r.get("client_id", ""))
            if r.get("action") == "mcp-only":
                print(f"    {C.YELLOW}!{C.RESET} {name:<18s} MCP only — "
                      f"read {C.BCYAN}memee://persona{C.RESET}")
                if r.get("note"):
                    print(f"        {C.DIM}{r['note']}{C.RESET}")
                continue
            mark = C.DIM + "(dry run) " + C.RESET if not r.get("wrote") else ""
            print(f"    {C.GREEN}✓{C.RESET} {name:<18s} {mark}{r['action']} "
                  f"{C.DIM}{r.get('path', '')}{C.RESET}")

    # Duplicate Memee hooks warning (v2.4.7). Prints whenever the scan
    # found at least one unmarked Memee entry shadowing a marked one.
    # The fix is `memee doctor --fix-hooks` (or `memee setup --no-mcp`),
    # both of which call merge_hooks() and collapse them.
    dup_hooks = results.get("dup_hooks") or []
    if dup_hooks:
        print(f"\n  {C.BOLD}Hooks duplication:{C.RESET}")
        for finding in dup_hooks:
            events = finding.get("events", {})
            event_summary = ", ".join(
                f"{ev}×{count}" for ev, count in events.items()
            )
            print(
                f"    {C.YELLOW}!{C.RESET} {finding['tool']}: "
                f"{finding['total_extra']} unmarked Memee entries "
                f"shadowing marked ones (fires 2x per event)"
            )
            print(f"      {C.DIM}{finding['path']}{C.RESET}")
            if event_summary:
                print(f"      {C.DIM}events: {event_summary}{C.RESET}")
            print(f"      {C.BOLD}Fix:{C.RESET} memee doctor --fix-hooks")
            print(f"           {C.DIM}Or: memee setup --no-mcp{C.RESET}")

    # Hook installation report — what was just written (or would be in
    # dry-run). Only print this section if doctor actually touched hooks.
    hook_results = results.get("hooks") or []
    if hook_results:
        dry = " (dry run — no changes)" if results.get("dry_run") else ""
        print(f"\n  {C.BOLD}Hooks{dry}:{C.RESET}")
        for hr in hook_results:
            label = hr.get("tool", hr.get("path", "?"))
            if hr.get("skipped_reason"):
                print(
                    f"    {C.YELLOW}!{C.RESET} {label}: "
                    f"{C.DIM}{hr['skipped_reason']}{C.RESET}"
                )
                continue
            diff = hr.get("diff", {})
            added = sum(len(v) for v in diff.get("added", {}).values())
            removed = sum(len(v) for v in diff.get("removed", {}).values())
            changed = sum(len(v) for v in diff.get("changed", {}).values())
            wrote = hr.get("wrote", False)
            backup = hr.get("backup_path")
            if wrote or results.get("dry_run"):
                action = "would write" if results.get("dry_run") else "wrote"
                print(
                    f"    {C.GREEN}✓{C.RESET} {label}: {action} "
                    f"+{added} ~{changed} -{removed} hooks"
                    + (f"  {C.DIM}backup: {backup}{C.RESET}" if backup else "")
                )
            else:
                print(
                    f"    {C.DIM}-{C.RESET} {label}: nothing to do"
                )

    # Show the manual snippet when no MCP client was detected — mirrors the
    # installer behaviour, so an agent running in an unsupported client still
    # learns how to wire Memee in. (CLI-only tools like ollama don't count.)
    if not any_mcp_detected:
        print()
        print(f"    {C.DIM}No MCP client detected. If you use one not auto-configured,{C.RESET}")
        print(f"    {C.DIM}add this to its settings file:{C.RESET}")
        print(f'      {C.BCYAN}{{"mcpServers": {{"memee": {{"command": "memee", "args": ["serve"]}}}}}}{C.RESET}')

    # Cross-encoder reranker status. Default-on when the HF cache is warm;
    # off + actionable hint when the weights aren't on disk.
    rr = results.get("rerank") or {}
    print(f"\n  {C.BOLD}Reranker:{C.RESET}")
    if rr.get("enabled"):
        if rr.get("source") == "env_explicit":
            print(f"    {C.GREEN}✓{C.RESET} rerank: enabled (MEMEE_RERANK_MODEL)")
        else:
            print(f"    {C.GREEN}✓{C.RESET} rerank: enabled (cached)")
    else:
        if rr.get("source") == "kill_switch":
            print(f"    {C.YELLOW}!{C.RESET} rerank: disabled (MEMEE_RERANK kill switch)")
        elif rr.get("error"):
            print(f"    {C.YELLOW}!{C.RESET} rerank: disabled ({rr['error']})")
        else:
            print(f"    {C.YELLOW}!{C.RESET} rerank: disabled (no model cached; pip install memee[rerank] then memee embed --download-rerank)")

    # Update check — passive PyPI poll, 24h cache. Honest about what we
    # know: ✓ when up to date, ! when an upgrade is available with the
    # one-liner the user needs, dim "—" when offline / disabled / can't
    # determine.
    upd = results.get("update") or {}
    print(f"\n  {C.BOLD}Update:{C.RESET}")
    if upd.get("source") == "disabled":
        print(f"    {C.DIM}-{C.RESET} disabled (MEMEE_NO_UPDATE_CHECK)")
    elif upd.get("available") and upd.get("latest"):
        print(
            f"    {C.YELLOW}!{C.RESET} memee {upd.get('current')} → "
            f"{upd['latest']} available"
        )
        print(f"      {C.BOLD}Run:{C.RESET} pipx upgrade memee")
    elif upd.get("latest"):
        same = upd.get("current") == upd["latest"]
        print(
            f"    {C.GREEN}✓{C.RESET} "
            + (f"up to date ({upd['latest']} = latest on PyPI)" if same
               else f"{upd.get('current')}, newer than PyPI ({upd['latest']})")
        )
    else:
        print(
            f"    {C.DIM}-{C.RESET} couldn't reach PyPI "
            f"(offline?) — running {upd.get('current') or '?'}"
        )

    # Knowledge Health
    kh = results["knowledge"]
    if not kh.get("empty") and not kh.get("error"):
        print(f"\n  {C.BOLD}Knowledge:{C.RESET}")
        print(f"    {C.GREEN}✓{C.RESET} Canon: {kh.get('canon', 0)} memories")
        print(f"    {C.GREEN}✓{C.RESET} Validated: {kh.get('validated', 0)} memories")
        print(f"    {C.GREEN}✓{C.RESET} Avg confidence: {kh.get('avg_confidence', 0):.0%}")
        print(f"    {C.GREEN}✓{C.RESET} Graph: {kh.get('connections', 0)} connections")
        stale = kh.get("stale_hypotheses", 0)
        if stale > 10:
            print(f"    {C.YELLOW}!{C.RESET} {stale} unvalidated hypotheses (run: memee dream)")
        else:
            print(f"    {C.GREEN}✓{C.RESET} Stale hypotheses: {stale}")

    # Nightly dream schedule. The engine that promotes hypotheses to canon
    # is only as good as its cadence — say plainly whether anything runs it.
    sched = results.get("schedule") or {}
    print(f"\n  {C.BOLD}Nightly dream:{C.RESET}")
    if sched.get("error"):
        print(f"    {C.DIM}-{C.RESET} status unavailable ({sched['error']})")
    elif not sched.get("supported"):
        print(
            f"    {C.DIM}-{C.RESET} scheduling unsupported on "
            f"{sched.get('platform', '?')} — run `memee dream` manually"
        )
    elif sched.get("installed"):
        when = sched.get("schedule") or "?"
        if sched.get("loaded", True):
            print(f"    {C.GREEN}✓{C.RESET} scheduled daily at {when}")
        else:
            print(
                f"    {C.YELLOW}!{C.RESET} scheduled at {when} but launchd has "
                f"not loaded it (loads on next login)"
            )
        print(f"    {C.DIM}log: {sched.get('log', '')}{C.RESET}")
    else:
        print(f"    {C.YELLOW}!{C.RESET} not scheduled — dream never runs on its own")
        print(f"      {C.BOLD}Run:{C.RESET} memee dream-schedule install")
    last = sched.get("last") or {}
    if last.get("errors"):
        print(f"    {C.YELLOW}!{C.RESET} the last run ({last.get('at', '?')}) had "
              f"{len(last['errors'])} failed step(s):")
        for err in last["errors"][:5]:
            print(f"      {C.DIM}{err}{C.RESET}")

    # Remote connector. The path that lets the Claude / ChatGPT app on a
    # phone reach this Memee. Doctor used to be silent about it, so a user
    # who never set it up had no signal that the whole mobile story was
    # off. Say plainly whether the server is loaded, the Funnel is open,
    # and anyone has authorized.
    conn = results.get("connector") or {}
    print(f"\n  {C.BOLD}Remote connector (Claude / ChatGPT app):{C.RESET}")
    if conn.get("error"):
        print(f"    {C.DIM}-{C.RESET} status unavailable ({conn['error']})")
    elif not conn.get("supported"):
        print(
            f"    {C.DIM}-{C.RESET} connector is macOS-only for now "
            f"({conn.get('platform', '?')})"
        )
    elif conn.get("installed"):
        if conn.get("loaded"):
            print(f"    {C.GREEN}✓{C.RESET} server running (LaunchAgent loaded)")
        else:
            print(
                f"    {C.YELLOW}!{C.RESET} server configured but not loaded "
                f"(loads on next login)"
            )
        if conn.get("funnel"):
            print(f"    {C.GREEN}✓{C.RESET} Tailscale Funnel open")
        else:
            print(
                f"    {C.YELLOW}!{C.RESET} Funnel not open "
                f"(run: memee connector up)"
            )
        if conn.get("authorized"):
            print(f"    {C.GREEN}✓{C.RESET} authorized (an app has connected)")
        else:
            print(
                f"    {C.DIM}-{C.RESET} not authorized yet — approve in the app "
                f"with your owner code (memee connector code)"
            )
        if conn.get("url"):
            print(f"    {C.DIM}URL: {conn['url']}{C.RESET}")
    else:
        print(
            f"    {C.YELLOW}!{C.RESET} not set up — use Memee from the Claude "
            f"app on your phone with:"
        )
        print(f"      {C.BOLD}Run:{C.RESET} memee connector up")

    # End-to-end smoke probe (v2.2.5, opt-in via --smoke)
    smoke = results.get("smoke")
    if smoke is not None:
        print(f"\n  {C.BOLD}End-to-end probe:{C.RESET}")
        for step in smoke.get("steps", []):
            label = step.get("name", "?")
            ms = step.get("ms", 0.0)
            if step.get("ok"):
                print(f"    {C.GREEN}✓{C.RESET} {label:<10s} {C.DIM}{ms} ms{C.RESET}")
            else:
                err = step.get("error", "")
                print(
                    f"    {C.RED}✗{C.RESET} {label:<10s} {C.DIM}{ms} ms{C.RESET}"
                    + (f"  {C.RED}{err}{C.RESET}" if err else "")
                )
        total = smoke.get("elapsed_ms", 0.0)
        if smoke.get("ok"):
            print(
                f"    {C.BGREEN}✓ pipeline healthy{C.RESET} "
                f"{C.DIM}({total} ms total){C.RESET}"
            )
        else:
            # Loud failure — exit code is set elsewhere if we add one;
            # for now the message is the signal.
            print(
                f"    {C.BRED}✗ pipeline broken{C.RESET} "
                f"{C.DIM}({total} ms before failure){C.RESET}"
            )

    # Issues + Fixes
    issues = [i for i in results["issues"] if i.get("tool", "") not in results.get("fixed", [])]
    fixed = results.get("fixed", [])

    if fixed:
        print(f"\n  {C.BGREEN}━━━ FIXED ━━━{C.RESET}")
        for name in fixed:
            if name == "multi_install":
                print(
                    f"    {C.GREEN}✓{C.RESET} Removed the shadowing memee "
                    f"install. Open a new shell (or run `hash -r`) to refresh PATH."
                )
            elif name == "dream_schedule":
                when = (results.get("schedule") or {}).get("schedule") or "03:30"
                print(
                    f"    {C.GREEN}✓{C.RESET} Nightly dream scheduled at {when}."
                )
            else:
                print(f"    {C.GREEN}✓{C.RESET} {name} configured. Restart to activate.")

    # Honest end-state. A brand-new install with an empty DB and nothing
    # connected used to print "ALL HEALTHY" — technically true, useless in
    # practice. Distinguish "healthy and doing something" from "healthy but
    # empty and unconnected", and always point at the two commands that
    # turn it into a working product.
    db_memories = int((results.get("database") or {}).get("memories") or 0)
    conn = results.get("connector") or {}
    connected = bool(conn.get("installed"))
    not_useful = db_memories == 0 and not connected

    def _print_next_steps() -> None:
        print(f"\n  {C.BOLD}Next steps{C.RESET} — Memee is installed but not yet doing anything:")
        print(
            f"    {C.BCYAN}memee pack install starter{C.RESET}"
            f"   {C.DIM}seed it with ready-made memories{C.RESET}"
        )
        print(
            f"    {C.BCYAN}memee connector up{C.RESET}"
            f"           {C.DIM}use it from the Claude app on your phone{C.RESET}"
        )

    if issues:
        print(f"\n  {C.BYELLOW}━━━ ISSUES ({len(issues)}) ━━━{C.RESET}")
        for issue in issues:
            print(f"    {C.YELLOW}!{C.RESET} {issue['message']}")
        if not_useful:
            _print_next_steps()
    elif not_useful:
        print(f"\n  {C.BYELLOW}━━━ HEALTHY, BUT NOT YET USEFUL ━━━{C.RESET}")
        print(
            f"    {C.DIM}Everything works, but there are no memories and no "
            f"connector — so Memee has nothing to remember or serve yet.{C.RESET}"
        )
        _print_next_steps()
    else:
        print(f"\n  {C.BGREEN}━━━ ALL HEALTHY ━━━{C.RESET}")

    print()
