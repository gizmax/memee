"""``memee-hook-brief``: the thin per-prompt hook client. Stdlib only.

Claude Code runs the UserPromptSubmit hook before every answer. ``memee
brief`` pays for Python startup plus ``memee.cli`` -> pydantic-settings ->
SQLAlchemy on each run (0.7-1 s for a real prompt, 4-10 s on a loaded
machine) and can only route lexically, because loading the embedding model
per prompt is out of the question. This entry point imports nothing but the
standard library and two stdlib-only Memee modules (``engine.brief_terms``,
``engine.brief_trim``, ``provenance``) at import time, and:

1. reads the hook JSON from stdin;
2. leaves silently on chit-chat (``brief_terms.hook_prompt_is_silent``);
3. posts the payload to the running ``memee serve --transport http``'s local
   hook endpoint (:mod:`memee.hook_endpoint`), which has the model warm and
   routes with vectors, and prints the text it returns;
4. if no server is announced, it serves another brain, or it errors / times
   out, falls back to the in-process ``memee brief --fast`` (imported and
   called, never a subprocess).

The whole run honours ``MEMEE_BRIEF_HOOK_DEADLINE`` (default 8 s): past it
the process exits 0 with no output, before Claude Code's hook timeout.

Discovery: ``$MEMEE_HOME/hook-server.json`` (``~/.memee`` by default), which
the server writes on start; ``MEMEE_HOOK_PORT`` overrides its port. The
token is read from ``$MEMEE_HOME/hook-token`` and refused if the file is
readable by anyone but its owner.

Env knobs:

  MEMEE_HOOK_SERVER           0 = never ask the server (always in-process)
  MEMEE_HOOK_PORT             loopback port to use instead of the state file's
  MEMEE_HOOK_CONNECT_TIMEOUT  seconds to connect (default 0.3)
  MEMEE_HOOK_TIMEOUT          seconds for the whole request (default 4)
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

PROTOCOL_VERSION = 1
HOOK_PATH = "/_local/hook/brief"
TOKEN_HEADER = "x-memee-hook-token"
STATE_FILENAME = "hook-server.json"
TOKEN_FILENAME = "hook-token"
DEFAULT_CONNECT_TIMEOUT = 0.3
DEFAULT_TIMEOUT = 4.0
DEFAULT_DEADLINE = 8.0
#: Chars of the routed prompt sent to the server (it caps further).
MAX_PROMPT_CHARS = 8000


# ── Shared with the server (hook_endpoint imports these) ──


def memee_home() -> Path:
    return Path(os.environ.get("MEMEE_HOME") or (Path.home() / ".memee"))


def state_path() -> Path:
    return memee_home() / STATE_FILENAME


def token_path() -> Path:
    return memee_home() / TOKEN_FILENAME


def identity_for(*, path: str | None = None, url: str | None = None) -> str:
    """Fingerprint of a DB location (a digest, never the path/URL itself)."""
    if url:
        raw = "url:" + url.strip()
    else:
        raw = "path:" + os.path.realpath(os.path.expanduser(path or ""))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def client_db_identity() -> str:
    """The DB this process would open, from the environment alone."""
    url = (os.environ.get("MEMEE_DATABASE_URL") or "").strip()
    if url.lower().startswith(("postgresql", "postgres")):
        return identity_for(url=url)
    path = (os.environ.get("MEMEE_DB_PATH") or "").strip() or str(
        Path.home() / ".memee" / "memee.db"
    )
    return identity_for(path=path)


def brain_identity() -> str:
    return (os.environ.get("MEMEE_BRAIN") or "").strip() or "default"


# ── Client ──


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return value if value >= 0 else default


def _arm_deadline() -> None:
    """Exit 0, silently, past ``MEMEE_BRIEF_HOOK_DEADLINE`` (POSIX only)."""
    import atexit
    import signal

    seconds = _env_float("MEMEE_BRIEF_HOOK_DEADLINE", DEFAULT_DEADLINE)
    if seconds <= 0 or not hasattr(signal, "setitimer"):
        return

    def _bail(signum, frame):  # pragma: no cover - exercised in a subprocess
        os._exit(0)

    try:
        signal.signal(signal.SIGALRM, _bail)
        signal.setitimer(signal.ITIMER_REAL, seconds)
        # Python drops the handler while it shuts down; a timer still running
        # then would kill the process and show the user a hook error.
        atexit.register(signal.setitimer, signal.ITIMER_REAL, 0)
    except (ValueError, OSError):
        pass


def _read_stdin(timeout: float = 0.5) -> str:
    stdin = sys.stdin
    if stdin is None:
        return ""
    try:
        if stdin.isatty():
            return ""
    except Exception:
        return ""
    try:
        import select

        ready, _, _ = select.select([stdin.fileno()], [], [], timeout)
        if not ready:
            return ""
    except Exception:
        pass
    try:
        return stdin.read() or ""
    except Exception:
        return ""


def _parse_args(argv: list[str]) -> dict:
    """The few ``memee brief`` options the hook passes; the rest is kept."""
    opts = {"project": ".", "budget": None, "format": "compact", "task": "", "extra": []}
    i = 0
    while i < len(argv):
        arg = argv[i]
        key, eq, val = arg.partition("=")
        names = {"--project": "project", "-p": "project", "--budget": "budget",
                 "-b": "budget", "--format": "format", "--task": "task", "-t": "task"}
        if key in names:
            if not eq:
                i += 1
                val = argv[i] if i < len(argv) else ""
            opts[names[key]] = val
        elif arg != "--fast":
            opts["extra"].append(arg)
        i += 1
    try:
        opts["budget"] = int(opts["budget"]) if opts["budget"] not in (None, "") else None
    except ValueError:
        opts["budget"] = None
    return opts


def _read_private_file(path: Path) -> str:
    """Contents of a file only its owner can read; ``""`` otherwise."""
    try:
        st = path.stat()
        if st.st_mode & 0o077:
            return ""
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return ""
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _pid_alive(pid) -> bool:
    """False only when ``pid`` certainly no longer exists."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except Exception:  # EPERM etc.: something is there
        return True
    return True


def _server_target() -> tuple[int, str] | None:
    """``(port, token)`` of a server serving *this* brain, else ``None``."""
    if os.environ.get("MEMEE_HOOK_SERVER", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    try:
        state = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = None
    port_env = (os.environ.get("MEMEE_HOOK_PORT") or "").strip()
    if not isinstance(state, dict) and not port_env:
        return None
    if isinstance(state, dict):
        if state.get("v") != PROTOCOL_VERSION:
            return None
        if state.get("db") != client_db_identity() or state.get("brain") != brain_identity():
            return None
        if not port_env and not _pid_alive(state.get("pid")):
            # A server killed by a signal never removes its file.
            return None
    try:
        port = int(port_env or state.get("port"))
    except (TypeError, ValueError, AttributeError):
        return None
    if not (0 < port < 65536):
        return None
    token = _read_private_file(token_path())
    if not token:
        return None
    return port, token


def ask_server(body: dict) -> str | None:
    """The server's brief text, or ``None`` for "fall back in-process"."""
    target = _server_target()
    if target is None:
        return None
    port, token = target
    import http.client
    import time

    connect_timeout = _env_float("MEMEE_HOOK_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT)
    total = _env_float("MEMEE_HOOK_TIMEOUT", DEFAULT_TIMEOUT)
    started = time.monotonic()
    data = json.dumps(body).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=connect_timeout or None)
    try:
        conn.connect()
        remaining = max(0.05, total - (time.monotonic() - started)) if total else None
        conn.sock.settimeout(remaining)
        conn.request(
            "POST", HOOK_PATH, body=data,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "Content-Length": str(len(data)),
                TOKEN_HEADER: token,
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        raw = resp.read(4 * 1024 * 1024)
        if resp.status != 200:
            return None
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return None
        text = payload.get("text")
        return text if isinstance(text, str) else None
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def run_in_process(raw_stdin: str, opts: dict) -> None:
    """The fallback: ``memee brief --fast`` in this process, same stdin."""
    import io

    args = ["brief", "--project", opts["project"], "--format", opts["format"] or "compact", "--fast"]
    if opts["budget"]:
        args += ["--budget", str(opts["budget"])]
    if opts["task"]:
        args += ["--task", opts["task"]]
    sys.stdin = io.StringIO(raw_stdin)
    try:
        from memee.cli import cli

        cli.main(args=args, prog_name="memee", standalone_mode=False)
    except SystemExit:
        pass
    except Exception as exc:  # a hook must never fail the prompt
        try:
            sys.stderr.write(f"memee brief: {exc}\n")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    if os.environ.get("MEMEE_QUIET"):
        return 0
    _arm_deadline()
    opts = _parse_args(list(sys.argv[1:] if argv is None else argv))
    raw = _read_stdin()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    from memee.provenance import HOOK_AGENT, current_agent, current_session, is_hook_payload

    if not is_hook_payload(payload) or opts["task"] or opts["extra"]:
        # A human at a terminal, an explicit --task, or options this client
        # does not know: the full CLI handles those.
        run_in_process(raw, opts)
        return 0

    prompt = payload.get("prompt") if isinstance(payload.get("prompt"), str) else ""
    routed = ""
    if prompt:
        from memee.engine.brief_terms import hook_prompt_is_silent
        from memee.engine.brief_trim import prompt_for_routing

        routed = prompt_for_routing(prompt)
        if hook_prompt_is_silent(routed):
            return 0
    elif payload.get("hook_event_name") == "UserPromptSubmit":
        return 0  # nothing was asked; this is not the start of a session

    body = {
        "v": PROTOCOL_VERSION,
        "prompt": routed[:MAX_PROMPT_CHARS],
        "project": os.path.abspath(os.path.expanduser(opts["project"] or ".")),
        "session_id": (current_session() or str(payload.get("session_id") or "")).strip()[:255],
        "hook_event_name": str(payload.get("hook_event_name") or "")[:64],
        "budget": opts["budget"],
        "format": opts["format"] or "compact",
        # The hook's environment decides, not the server's.
        "quiet_percent": os.environ.get("MEMEE_BRIEF_QUIET_PERCENT", "0"),
        "agent": current_agent("") or HOOK_AGENT,
        "db": client_db_identity(),
        "brain": brain_identity(),
    }
    text = ask_server(body)
    if text is None:
        run_in_process(raw, opts)
        return 0
    if text:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
