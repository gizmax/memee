"""File-permission hygiene for Memee's own files.

Two halves:

* **Create private.** Logs under ``~/.memee`` (``learn.log``, ``dream.log``,
  the scheduled-job logs) quote transcript snippets, endpoint errors and
  memory titles. They are created 0600 — :func:`touch_private` before a
  launchd/cron redirect opens them (``O_CREAT`` only applies a mode when it
  actually creates the file, so a pre-created 0600 file stays 0600), and
  :func:`append_private` for the lines Memee writes itself.

* **Audit.** :func:`scan_permission_issues` is what ``memee doctor`` runs:
  a LaunchAgent plist carrying a secret (``MEMEE_*SECRET*`` / ``*TOKEN*``
  env var, or ``--path-secret`` / ``--token`` on the command line) that is
  readable beyond its owner; the path-secret guard still configured next to
  OAuth (it was the interim credential, OAuth replaced it); and logs or
  credential files under ``~/.memee`` readable by group/others.

Never reads a secret's *value* into a message: issues name the file, the
key and the mode, nothing else.
"""

from __future__ import annotations

import os
import plistlib
import re
import stat
from pathlib import Path
from typing import Any

PRIVATE_MODE = 0o600

# Env-var names that hold a credential: ``MEMEE_PATH_SECRET``,
# ``MEMEE_TOKEN``, ``GITHUB_TOKEN``, ``ACCESS_TOKEN_X``, ``MEMEE_LLM_API_KEY``.
# TOKEN has to be a whole ``_``-separated word, so ``MAX_TOKENS`` (a limit,
# not a credential) does not count.
_SECRET_KEY = re.compile(
    r"^(MEMEE_\w*SECRET\w*|(\w+_)?TOKEN(_\w+)?|(\w+_)?API_KEY)$", re.IGNORECASE
)
# CLI flags whose *next* argument (or ``=value``) is a credential.
_SECRET_FLAGS = ("--path-secret", "--token")

PATH_SECRET_ENV = "MEMEE_PATH_SECRET"
PUBLIC_URL_ENV = "MEMEE_PUBLIC_URL"

# Files under ~/.memee that must never be group/world-readable even though
# they are not ``*.log``.
SENSITIVE_FILES = ("oauth-owner-code", "oauth-state.sqlite")


# ── create private ──────────────────────────────────────────────────────


def touch_private(path: Path) -> None:
    """Make sure ``path`` exists with mode 0600. Never raises."""
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, PRIVATE_MODE)
        os.close(fd)
        os.chmod(path, PRIVATE_MODE)
    except OSError:
        pass


def append_private(path: Path, text: str) -> None:
    """Append ``text`` to ``path``, creating it 0600. Raises on I/O error
    (callers on a never-raise path wrap it)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, PRIVATE_MODE)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(text)


# ── audit ───────────────────────────────────────────────────────────────


def _mode(path: Path) -> int | None:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None


def _too_open(mode: int | None) -> bool:
    return mode is not None and bool(mode & 0o077)


def _plist_secret_keys(spec: dict[str, Any]) -> list[str]:
    """Names (never values) of the credentials a LaunchAgent spec carries."""
    names: list[str] = []
    env = spec.get("EnvironmentVariables")
    if isinstance(env, dict):
        names += [str(k) for k in env if _SECRET_KEY.match(str(k)) and env.get(k)]
    args = spec.get("ProgramArguments")
    if isinstance(args, list):
        for a in args:
            a = str(a)
            for flag in _SECRET_FLAGS:
                if a == flag or a.startswith(flag + "="):
                    names.append(flag)
    return sorted(set(names))


def _plist_guards(spec: dict[str, Any]) -> tuple[bool, bool]:
    """(path-secret configured, OAuth configured) for one LaunchAgent spec."""
    env = spec.get("EnvironmentVariables")
    env = env if isinstance(env, dict) else {}
    args = [str(a) for a in (spec.get("ProgramArguments") or []) if a is not None]
    path_secret = bool(env.get(PATH_SECRET_ENV)) or any(
        a == "--path-secret" or a.startswith("--path-secret=") for a in args
    )
    oauth = bool(env.get(PUBLIC_URL_ENV)) or any(
        a == "--public-url" or a.startswith("--public-url=") for a in args
    )
    return path_secret, oauth


def _is_memee_spec(spec: dict[str, Any], path: Path) -> bool:
    blob = " ".join(
        [str(spec.get("Label") or ""), path.name]
        + [str(a) for a in (spec.get("ProgramArguments") or [])]
        + [str(spec.get("Program") or "")]
    ).lower()
    env = spec.get("EnvironmentVariables")
    has_memee_env = isinstance(env, dict) and any(str(k).startswith("MEMEE_") for k in env)
    return "memee" in blob or has_memee_env


def scan_permission_issues(
    *,
    memee_home: Path | None = None,
    launch_agents: Path | None = None,
    environ: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Every permission / guard problem doctor should warn about.

    Each issue is ``{"type", "path", "message", ...}`` with only file names,
    key names and octal modes — never a secret value. POSIX only: on Windows
    the mode bits mean nothing and the mode checks are skipped.
    """
    if memee_home is None:
        memee_home = Path(os.environ.get("MEMEE_HOME") or (Path.home() / ".memee"))
    if launch_agents is None:
        launch_agents = Path(os.environ.get("HOME") or str(Path.home())) / "Library" / "LaunchAgents"
    environ = dict(os.environ) if environ is None else environ
    posix = os.name != "nt"
    issues: list[dict[str, Any]] = []

    # 1. LaunchAgent plists carrying a secret, readable beyond the owner;
    # 2. path-secret + OAuth configured together on one server.
    if launch_agents.is_dir():
        for p in sorted(launch_agents.glob("*.plist")):
            try:
                spec = plistlib.loads(p.read_bytes())
            except Exception:
                continue
            if not isinstance(spec, dict) or not _is_memee_spec(spec, p):
                continue
            keys = _plist_secret_keys(spec)
            mode = _mode(p)
            if posix and keys and _too_open(mode):
                issues.append({
                    "type": "plist_secret_perms",
                    "path": str(p),
                    "mode": f"{mode:o}",
                    "keys": keys,
                    "message": (
                        f"{p} holds a secret ({', '.join(keys)}) but is mode "
                        f"{mode:o}; run: chmod 600 {p}"
                    ),
                })
            path_secret, oauth = _plist_guards(spec)
            if path_secret and oauth:
                issues.append({
                    "type": "path_secret_with_oauth",
                    "path": str(p),
                    "message": (
                        f"{p} runs the path-secret guard next to OAuth "
                        f"({PATH_SECRET_ENV} + {PUBLIC_URL_ENV}). The path "
                        "secret was the interim credential; drop it once the "
                        "OAuth connector works."
                    ),
                })

    if environ.get(PATH_SECRET_ENV) and environ.get(PUBLIC_URL_ENV):
        issues.append({
            "type": "path_secret_with_oauth",
            "path": "environment",
            "message": (
                f"{PATH_SECRET_ENV} and {PUBLIC_URL_ENV} are both set in this "
                "shell: `memee serve` would keep the path-secret guard open "
                "next to OAuth."
            ),
        })

    # 3. Logs and credential files under ~/.memee readable by group/others.
    if posix and memee_home.is_dir():
        candidates = sorted(memee_home.glob("*.log")) + [
            memee_home / name for name in SENSITIVE_FILES
        ]
        for f in candidates:
            if not f.is_file():
                continue
            mode = _mode(f)
            if _too_open(mode):
                kind = "log_perms" if f.suffix == ".log" else "sensitive_file_perms"
                issues.append({
                    "type": kind,
                    "path": str(f),
                    "mode": f"{mode:o}",
                    "message": f"{f} is mode {mode:o}; run: chmod 600 {f}",
                })

    return issues
