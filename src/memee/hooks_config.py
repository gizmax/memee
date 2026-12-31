"""Hook installation for Claude Code (and Claude-Code-compatible clients).

This is the "loop disappears" piece: writing settings.json `hooks` so the
agent's harness — not the agent itself — calls Memee on session start, on
every user prompt, and on Stop. The agent doesn't have to remember anything;
the runtime injects briefings and runs the post-task review automatically.

Real Claude Code hooks shape (verified against ~/.claude/settings.json):

    {
      "hooks": {
        "SessionStart": [
          {
            "matcher": "",
            "hooks": [
              {"type": "command", "command": "memee brief --project ..."}
            ]
          }
        ],
        "UserPromptSubmit": [...],
        "Stop": [...]
      }
    }

Each event maps to a list of {matcher, hooks} blocks; each block has a list
of {type, command} entries. We tag every Memee-installed entry with a
``"_memee": true`` marker so re-runs replace cleanly without clobbering the
user's other hooks.

Cursor and Continue: as of 2026-04 their MCP config files (``~/.cursor/mcp.json``,
Continue's config.json) accept ``mcpServers`` but not a ``hooks`` block — they
have no notion of harness-level command hooks. We document that in the doctor
output rather than silently failing.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

# Stable marker so we can recognise (and replace / remove) hooks Memee owns
# without touching anyone else's commands. Must be a JSON-friendly key; we
# attach it on every command dict we write.
MEMEE_MARK = "_memee"

#: Seconds Claude Code waits for a ``memee brief`` hook before killing it.
BRIEF_HOOK_TIMEOUT = 10


def _hook_memee_command() -> str:
    """The ``memee`` executable to spawn from a hook, shell-quoted.

    Resolved to an absolute path when memee isn't on the global PATH, because
    Claude Code runs hooks through ``/bin/sh`` with no venv on PATH. Falls back
    to the bare name if resolution fails (its own quoting is a no-op there).
    """
    import shlex

    try:
        from memee.doctor_clients import resolve_memee_command

        return shlex.quote(resolve_memee_command())
    except Exception:  # pragma: no cover — never let this break hook install
        return "memee"


HOOK_CLIENT_NAME = "memee-hook-brief"


def _hook_brief_command(memee_cmd: str) -> str | None:
    """The thin hook client (``memee-hook-brief``), shell-quoted, or ``None``.

    Looked up beside the resolved ``memee`` first (same venv/bin), then on
    PATH. ``None`` when it is not installed — an editable install made before
    the entry point existed — so the hook keeps ``memee brief`` rather than
    pointing at a command that does not exist.
    """
    import shlex
    import shutil

    try:
        exe = HOOK_CLIENT_NAME + (".exe" if os.name == "nt" else "")
        unquoted = shlex.split(memee_cmd)[0] if memee_cmd else ""
        if os.path.isabs(unquoted):
            beside = os.path.join(os.path.dirname(unquoted), exe)
            if os.path.exists(beside):
                return shlex.quote(beside)
        found = shutil.which(HOOK_CLIENT_NAME)
        if found:
            return shlex.quote(os.path.realpath(found))
    except Exception:  # pragma: no cover — never let this break hook install
        return None
    return None


def memee_hook_definitions() -> dict[str, list[dict]]:
    """The canonical set of hooks Memee installs, keyed by event name.

    Each value is a list of ``{type, command, _memee}`` entries — the inner
    ``hooks`` array of one matcher block. Commands reference ``$CLAUDE_*``
    env vars Claude Code provides at hook execution time.

    The ``Stop`` hook is ``memee learn --auto``, which is itself silent on
    no-op (and prints a single structured line otherwise). Claude Code
    surfaces hook stdout in the conversation, which is exactly where we
    want a "patterns followed / warnings violated" summary to land.

    The ``UserPromptSubmit`` brief is ``memee brief --format compact``,
    also written to stdout — Claude Code shows the briefing to the agent
    on the next turn. If the client doesn't render hook stdout we still
    pay nothing: the briefing runs against the local DB and exits.

    The ``memee`` in each command is resolved to an absolute path when it is
    not on the global PATH: Claude Code runs hooks via ``/bin/sh``, which does
    NOT inherit a ``pip install -e`` venv's bin — a bare ``memee`` then fails
    with "command not found" and the hook silently does nothing.
    """
    m = _hook_memee_command()
    # The brief hooks go through the thin client when it is installed: it
    # asks the running server (model warm, vector routing) and falls back to
    # the same `memee brief --fast` in-process. Same flags either way.
    hb = _hook_brief_command(m)
    brief_cmd = hb if hb else f"{m} brief"
    return {
        "SessionStart": [
            {
                "type": "command",
                "command": (
                    f'{brief_cmd} --project "$CLAUDE_PROJECT_DIR" '
                    "--format compact --budget 300 --fast"
                ),
                # A brief is a few hundred ms; a locked DB or a cold disk
                # must not hold the session start. Claude Code kills the
                # hook at the timeout and carries on without it.
                "timeout": BRIEF_HOOK_TIMEOUT,
                MEMEE_MARK: True,
            },
            # Catch-up miner. SessionEnd (below) fires only on a clean
            # exit — a closed window, Ctrl-C, a crash or a laptop sleep
            # never trigger it, and on the real machine that left 57 of 61
            # transcripts unmined. At the next session start this mines the
            # oldest unhandled transcripts, bounded (--max 5 / 8 s budget
            # by default) and silent on stdout; the registry keeps it from
            # re-mining what the hook already handled. Same timeout cap as
            # SessionEnd so a slow disk never delays a session start.
            {
                "type": "command",
                "command": f"{m} learn --catch-up",
                "timeout": 15,
                MEMEE_MARK: True,
            },
        ],
        "UserPromptSubmit": [
            {
                "type": "command",
                # v2.2.2: pass --project so per-prompt briefs route against
                # the right project. SessionStart already passes it; the
                # asymmetry meant UserPromptSubmit briefs picked whatever
                # CWD the hook ran in, which is unreliable in nested or
                # multi-root workflows.
                # No ``--task``: Claude Code exports no prompt variable
                # (``$CLAUDE_USER_PROMPT`` never existed and expanded to
                # ""); ``brief`` reads ``prompt`` from the stdin payload.
                "command": (
                    f'{brief_cmd} --project "$CLAUDE_PROJECT_DIR" '
                    "--budget 200 --format compact --fast"
                ),
                # Runs before every answer: same cap as the SessionStart brief.
                "timeout": BRIEF_HOOK_TIMEOUT,
                MEMEE_MARK: True,
            }
        ],
        "Stop": [
            {
                "type": "command",
                "command": f"{m} learn --auto",
                MEMEE_MARK: True,
            }
        ],
        # v2.4.21 (plan 2.1) — session write-back. Claude Code hands a
        # SessionEnd hook a JSON payload on stdin carrying ``session_id``,
        # ``transcript_path`` and ``cwd``; ``--transcript-stdin`` reads it
        # and mines the conversation for corrections the operator made,
        # explicit ``memee:`` markers, and an unfinished-work handoff.
        #
        # Unlike Stop, this one is silent on stdout by contract: the
        # session is already over, so there is no agent left to read a
        # receipt. Everything it has to say goes to stderr and
        # ``~/.memee/learn.log``, and the command exits 0 unconditionally.
        "SessionEnd": [
            {
                "type": "command",
                "command": f"{m} learn --transcript-stdin",
                # Mining a transcript is bounded work, but a pathological
                # session (a huge transcript, a slow disk) must not hang the
                # harness teardown. Cap it explicitly (plan #7); Claude Code
                # kills the hook at the timeout and moves on.
                "timeout": 15,
                MEMEE_MARK: True,
            }
        ],
    }


# Subcommands Memee writes into hook commands. Used by the pre-marker
# heuristic in _is_memee_entry so an unmarked pre-v2.0.1 install is still
# recognised (and replaced) on re-run rather than duplicated alongside the
# new marked entry. Keep this in sync with memee_hook_definitions() above.
_MEMEE_KNOWN_HOOK_SUBCOMMANDS = frozenset({"brief", "learn", "pulse", "doctor"})


_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _split_env_prefix(cmd: str) -> tuple[str, str]:
    """``("VAR='x' ", "memee learn …")`` for a command with leading shell
    assignments, ``("", cmd)`` otherwise. The prefix keeps its quoting."""
    rest = cmd.lstrip()
    start = rest
    while _ENV_ASSIGNMENT.match(rest):
        m = re.match(r"""(?:[^\s'"\\]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+\s+""", rest)
        if m is None:
            break
        rest = rest[m.end():]
    return start[: len(start) - len(rest)], rest


def _command_key(cmd: str) -> tuple[str, ...]:
    """What a Memee hook command does, without env, path or option values."""
    import shlex

    _, bare = _split_env_prefix(cmd)
    try:
        parts = shlex.split(bare)
    except ValueError:
        parts = bare.split()
    if not parts:
        return ()
    name = os.path.basename(parts[0]).lower().removesuffix(".exe")
    if name == HOOK_CLIENT_NAME or parts[1:2] == ["brief"]:
        return ("brief",)
    return tuple(parts[1:3])


def _is_memee_entry(entry: dict) -> bool:
    """True if this command dict was written by Memee.

    Two paths:

    1. The explicit marker (``_memee: true``) we've shipped since v2.0.1.
    2. A pre-v2.0.1 heuristic: the command string starts with ``memee ``
       (literal, with a trailing space) and the next token is one of our
       known subcommands (``brief``, ``learn``, ``pulse``, ``doctor``).

    Path 2 is what fixes the v2.4.6 live-install duplicate-hook bug:
    users who first installed Memee before the marker existed had
    *unmarked* entries that ``merge_hooks`` couldn't see, so every
    subsequent ``memee setup`` added a *second* marker'd entry alongside
    them. Result: each hook event fired the Memee command twice. Catching
    the unmarked entries here means the next ``setup`` (or
    ``doctor --fix-hooks``) collapses them into a single marker'd entry.
    """
    if not isinstance(entry, dict):
        return False
    if entry.get(MEMEE_MARK) is True:
        return True
    cmd = entry.get("command")
    if not isinstance(cmd, str):
        return False
    # Split the command line and look at the executable's BASENAME, so both a
    # bare ``memee brief …`` and an absolute ``/path/to/.venv/bin/memee brief …``
    # (what we now write to survive /bin/sh's PATH) are recognised as ours.
    import os
    import shlex

    # A user may prefix the command with settings (``MEMEE_X=… memee learn``).
    _, cmd = _split_env_prefix(cmd)
    try:
        parts = shlex.split(cmd.strip())
    except ValueError:
        parts = cmd.strip().split()
    if parts and os.path.basename(parts[0]).lower() in (
        HOOK_CLIENT_NAME, HOOK_CLIENT_NAME + ".exe"
    ):
        return True
    if len(parts) < 2:
        return False
    if os.path.basename(parts[0]).lower() not in ("memee", "memee.exe"):
        return False
    return parts[1] in _MEMEE_KNOWN_HOOK_SUBCOMMANDS


def merge_hooks(
    config: dict,
    hook_defs: dict[str, list[dict]] | None = None,
) -> dict:
    """Merge Memee hooks into a settings.json-shaped config.

    Idempotent: existing Memee entries (marked) are replaced, all other
    entries (including the user's own hooks under the same event) are
    preserved. The user's matcher blocks survive untouched; we just add or
    update one Memee-owned matcher block per event.

    Behaviour:
      * If ``config["hooks"]`` is absent, create it.
      * For each Memee event, find a matcher block whose inner ``hooks``
        contains a Memee-marked entry. If found, replace its inner ``hooks``
        with the fresh definition (this updates the command on a re-run
        when, say, the budget changes).
      * If no Memee-owned block exists for that event, append a new
        ``{matcher: "", hooks: [...]}`` block. The user's existing blocks
        keep running too — Claude Code fires every matching block.

    The function mutates and returns ``config``. Callers are expected to
    deep-copy beforehand if they need the pre-merge state for diffing.
    """
    if hook_defs is None:
        hook_defs = memee_hook_definitions()

    hooks_root = config.setdefault("hooks", {})
    if not isinstance(hooks_root, dict):
        # User had `hooks: null` or a list — bail to dict, but keep the old
        # value under a side key so they can recover if they care.
        config["_hooks_legacy"] = hooks_root
        hooks_root = config["hooks"] = {}

    for event, mem_entries in hook_defs.items():
        blocks = hooks_root.setdefault(event, [])
        if not isinstance(blocks, list):
            # Same defensive recovery as above, scoped to one event.
            hooks_root[f"_{event}_legacy"] = blocks
            blocks = hooks_root[event] = []

        # v2.4.7: scan ALL blocks (not just the first match) and strip
        # every Memee-shaped entry from every block. Pre-v2.4.7 stopped at
        # the first hit, which left a *second* unmarked Memee entry — in
        # a different matcher block — untouched. That second entry is the
        # exact pre-v2.0.1 duplicate-hook bug the live install hit. After
        # stripping everywhere, place ONE fresh marker'd block at the end.
        had_any_memee = False
        prefixes: dict[tuple[str, ...], str] = {}
        for block in blocks:
            if not isinstance(block, dict):
                continue
            inner = block.get("hooks", [])
            if not isinstance(inner, list):
                continue
            if any(_is_memee_entry(e) for e in inner):
                had_any_memee = True
                for e in inner:
                    cmd = e.get("command") if _is_memee_entry(e) else None
                    prefix = _split_env_prefix(cmd)[0] if isinstance(cmd, str) else ""
                    if prefix:
                        prefixes[_command_key(cmd)] = prefix
                # Keep foreign entries the user manually added inside the
                # same block; drop everything we recognise as ours.
                block["hooks"] = [
                    e for e in inner if not _is_memee_entry(e)
                ]
                # Normalise matcher so Claude Code sees a well-formed block.
                block.setdefault("matcher", "")

        # Always append a single fresh marker'd Memee block. If
        # ``had_any_memee`` is True we just stripped the old entries above;
        # if False this is a fresh install. Either way one block goes in.
        # Settings the user put in front of a command survive the rewrite.
        fresh = [
            {**e, "command": prefixes.get(_command_key(e["command"]), "") + e["command"]}
            if isinstance(e.get("command"), str) else e
            for e in mem_entries
        ]
        blocks.append({"matcher": "", "hooks": fresh})
        # Silence the unused-variable lint without obscuring intent.
        del had_any_memee

        # Sweep: drop blocks whose inner ``hooks`` list is empty. This
        # happens when the only entries in a block were unmarked Memee
        # entries that the heuristic above identified and stripped (the
        # replace branch produces a fresh marker'd list, but a block whose
        # ``hooks`` list got emptied via some other path would otherwise
        # leave a stale ``{"matcher": "", "hooks": []}`` skeleton behind).
        hooks_root[event] = [
            block for block in blocks
            if not (
                isinstance(block, dict)
                and isinstance(block.get("hooks"), list)
                and len(block["hooks"]) == 0
            )
        ]

    return config


def remove_memee_hooks(config: dict) -> dict:
    """Strip every Memee-marked entry, leaving the user's hooks intact.

    If a matcher block ends up with an empty ``hooks`` list after removal,
    the block itself is dropped (a no-op block is just noise). If an event
    ends up with no blocks, the event key is removed. If ``hooks`` ends up
    empty, the top-level key is removed too — the file looks the same as
    before Memee ever touched it.
    """
    hooks_root = config.get("hooks")
    if not isinstance(hooks_root, dict):
        return config

    for event in list(hooks_root.keys()):
        blocks = hooks_root.get(event)
        if not isinstance(blocks, list):
            continue
        new_blocks: list[dict] = []
        for block in blocks:
            if not isinstance(block, dict):
                new_blocks.append(block)
                continue
            inner = block.get("hooks", [])
            if not isinstance(inner, list):
                new_blocks.append(block)
                continue
            kept = [e for e in inner if not _is_memee_entry(e)]
            if kept:
                block["hooks"] = kept
                new_blocks.append(block)
            # else: drop the now-empty block entirely
        if new_blocks:
            hooks_root[event] = new_blocks
        else:
            del hooks_root[event]

    if not hooks_root:
        del config["hooks"]
    return config


def diff_hooks(before: dict, after: dict) -> dict:
    """Return a small summary of what changed in the hooks block.

    Used by ``--dry-run`` so the user sees concretely what we would write.
    Compares only Memee-owned entries (marker present) for clarity.
    """
    def _memee_commands(cfg: dict) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for event, blocks in (cfg.get("hooks") or {}).items():
            cmds: list[str] = []
            if not isinstance(blocks, list):
                continue
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                for entry in block.get("hooks", []) or []:
                    if _is_memee_entry(entry):
                        cmds.append(entry.get("command", ""))
            if cmds:
                out[event] = cmds
        return out

    before_map = _memee_commands(before)
    after_map = _memee_commands(after)
    added: dict[str, list[str]] = {}
    removed: dict[str, list[str]] = {}
    changed: dict[str, list[tuple[str, str]]] = {}

    all_events = set(before_map) | set(after_map)
    for event in all_events:
        b = before_map.get(event, [])
        a = after_map.get(event, [])
        if b and not a:
            removed[event] = b
        elif a and not b:
            added[event] = a
        elif a != b:
            changed[event] = list(zip(b, a))
    return {"added": added, "removed": removed, "changed": changed}


# ── File-level helpers (read / backup / write) ──


def read_settings(path: Path) -> tuple[dict, bool]:
    """Read a settings.json file, returning (config, existed).

    Missing file → ``({}, False)``. Existing-but-broken JSON raises
    ``ValueError`` — the caller is expected to back the file up and bail,
    matching the existing 1.0.4 behaviour in ``doctor.configure_tool``.
    """
    if not path.exists():
        return {}, False
    raw = path.read_text()
    if not raw.strip():
        return {}, True
    try:
        cfg = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"{path} is not valid JSON: {e}") from e
    if not isinstance(cfg, dict):
        raise ValueError(f"{path}: top-level must be an object, got {type(cfg).__name__}")
    return cfg, True


def backup_settings(path: Path) -> Path | None:
    """Copy ``path`` to ``path.bak.<UTC-timestamp>`` and return the backup path.

    Returns None if the source file doesn't exist (nothing to back up).
    Backups always include a timestamp so re-runs don't overwrite each other —
    we'd rather leak a few KB than lose a user's pre-Memee config.
    """
    if not path.exists():
        return None
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup = path.with_suffix(path.suffix + f".bak.{ts}")
    # On some filesystems (network mounts) shutil.copy2 metadata copy fails.
    # We only need byte fidelity; .read_bytes / .write_bytes is enough.
    backup.write_bytes(path.read_bytes())
    return backup


def atomic_write_json(path: Path, data: dict) -> None:
    """Write ``data`` as pretty JSON to ``path`` atomically.

    Mirrors ``doctor.configure_tool``'s safety: tmp file + os.replace so a
    Ctrl-C between open and close can't leave the user's file truncated.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


def install_hooks_for_tool(
    config_path: Path,
    *,
    dry_run: bool = False,
    backup: bool = True,
) -> dict:
    """Install Memee hooks into the given settings.json-style file.

    Returns a result dict::

        {
          "path": str,
          "existed": bool,
          "backup_path": str | None,
          "wrote": bool,
          "diff": {...},          # output of diff_hooks
          "skipped_reason": str | None,
        }

    Designed to be safe to call multiple times: re-running just normalises
    Memee entries to whatever ``memee_hook_definitions()`` currently says.
    """
    result: dict = {
        "path": str(config_path),
        "existed": False,
        "backup_path": None,
        "wrote": False,
        "diff": {"added": {}, "removed": {}, "changed": {}},
        "skipped_reason": None,
    }

    try:
        before, existed = read_settings(config_path)
    except ValueError as e:
        # Bad JSON → back up and refuse to overwrite. Surfaces as a doctor
        # warning; the user fixes their syntax and reruns.
        result["existed"] = config_path.exists()
        result["skipped_reason"] = str(e)
        if backup and config_path.exists():
            result["backup_path"] = str(backup_settings(config_path))
        return result

    result["existed"] = existed
    # Snapshot pre-merge state for diffing — json round-trip is the cheapest
    # deep-copy we have and avoids importing copy module.
    before_snapshot = json.loads(json.dumps(before))
    after = merge_hooks(before)
    result["diff"] = diff_hooks(before_snapshot, after)

    if dry_run:
        return result

    if existed and backup:
        result["backup_path"] = (
            str(backup_settings(config_path))
            if config_path.exists()
            else None
        )
    atomic_write_json(config_path, after)
    result["wrote"] = True
    return result


def uninstall_hooks_for_tool(
    config_path: Path,
    *,
    dry_run: bool = False,
    backup: bool = True,
) -> dict:
    """Remove Memee hooks from ``config_path``.

    Mirrors ``install_hooks_for_tool`` shape. If the file is missing or
    has no Memee hooks, returns ``wrote=False`` with no backup.
    """
    result: dict = {
        "path": str(config_path),
        "existed": config_path.exists(),
        "backup_path": None,
        "wrote": False,
        "diff": {"added": {}, "removed": {}, "changed": {}},
        "skipped_reason": None,
    }
    if not config_path.exists():
        result["skipped_reason"] = "config file does not exist"
        return result

    try:
        before, _ = read_settings(config_path)
    except ValueError as e:
        result["skipped_reason"] = str(e)
        return result

    before_snapshot = json.loads(json.dumps(before))
    after = remove_memee_hooks(json.loads(json.dumps(before)))
    diff = diff_hooks(before_snapshot, after)
    result["diff"] = diff

    # Fast path: nothing to remove.
    if not diff["removed"] and not diff["changed"]:
        result["skipped_reason"] = "no Memee hooks present"
        return result

    if dry_run:
        return result

    if backup:
        result["backup_path"] = str(backup_settings(config_path))
    atomic_write_json(config_path, after)
    result["wrote"] = True
    return result
