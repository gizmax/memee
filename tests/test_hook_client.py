"""``memee-hook-brief``: the thin, stdlib-only hook client.

Against a throwaway ``http.server`` on 127.0.0.1: server up (prints its
text), down / slow / erroring / another brain (falls back in-process),
chit-chat (silent, no request, no fallback), the token file's permissions,
the import surface (stdlib only) and the self-deadline.
"""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import memee
from memee import hook_client as hc

_SRC = str(Path(memee.__file__).resolve().parents[1])
TOKEN = "client-test-token-abcdefghijklmnop"


class _Server:
    def __init__(self, *, status=200, payload=None, delay=0.0):
        self.status = status
        self.payload = {"ok": True, "text": "  ✓ from the server"} if payload is None else payload
        self.delay = delay
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length)
                outer.requests.append({
                    "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": json.loads(body or b"{}"),
                })
                if outer.delay:
                    time.sleep(outer.delay)
                data = json.dumps(outer.payload).encode()
                try:
                    self.send_response(outer.status)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    for var in ("MEMEE_QUIET", "MEMEE_SESSION", "CLAUDE_SESSION_ID", "MEMEE_AGENT",
                "MEMEE_HOOK_SERVER", "MEMEE_HOOK_PORT", "MEMEE_BRAIN",
                "MEMEE_DATABASE_URL"):
        monkeypatch.delenv(var, raising=False)
    h = tmp_path / "memee-home"
    h.mkdir()
    monkeypatch.setenv("MEMEE_HOME", str(h))
    monkeypatch.setenv("MEMEE_DB_PATH", str(tmp_path / "client.db"))
    monkeypatch.setenv("MEMEE_BRIEF_HOOK_DEADLINE", "0")
    return h


def _announce(home: Path, port: int, *, db=None, brain="default", mode=0o600):
    (home / hc.STATE_FILENAME).write_text(json.dumps({
        "v": hc.PROTOCOL_VERSION, "host": "127.0.0.1", "port": port, "pid": 1,
        "db": db or hc.client_db_identity(), "brain": brain,
    }))
    tok = home / hc.TOKEN_FILENAME
    tok.write_text(TOKEN + "\n")
    os.chmod(tok, mode)


@pytest.fixture
def fallback(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(hc, "run_in_process", lambda raw, opts: calls.append({"raw": raw, "opts": opts}))
    return calls


def _run(monkeypatch, capsys, prompt="postgres connection pooling timeout",
         args=None, payload=None):
    if payload is None:
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "sess-c1",
                   "cwd": "/tmp", "prompt": prompt}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload) if payload else ""))
    rc = hc.main(args if args is not None else
                 ["--project", "/some/project", "--budget", "200", "--format", "compact", "--fast"])
    return rc, capsys.readouterr().out


def test_server_up_prints_its_text(home, monkeypatch, capsys, fallback):
    srv = _Server()
    try:
        _announce(home, srv.port)
        rc, out = _run(monkeypatch, capsys)
    finally:
        srv.close()
    assert rc == 0
    assert out == "  ✓ from the server\n"
    assert fallback == []
    req = srv.requests[0]
    assert req["path"] == hc.HOOK_PATH
    assert req["headers"][hc.TOKEN_HEADER] == TOKEN
    assert req["headers"]["host"] == f"127.0.0.1:{srv.port}"
    assert req["headers"]["content-type"] == "application/json"
    assert "origin" not in req["headers"]
    body = req["body"]
    assert body["prompt"] == "postgres connection pooling timeout"
    assert body["session_id"] == "sess-c1"
    assert body["hook_event_name"] == "UserPromptSubmit"
    assert body["agent"] == "claude-code-hook"
    assert body["project"] == "/some/project"
    assert body["budget"] == 200
    assert body["db"] == hc.client_db_identity()


def test_empty_server_text_prints_nothing(home, monkeypatch, capsys, fallback):
    srv = _Server(payload={"ok": True, "text": ""})
    try:
        _announce(home, srv.port)
        rc, out = _run(monkeypatch, capsys)
    finally:
        srv.close()
    assert out == "" and fallback == []


def test_env_session_and_agent_win_like_the_cli(home, monkeypatch, capsys, fallback):
    monkeypatch.setenv("MEMEE_SESSION", "env-session")
    monkeypatch.setenv("MEMEE_AGENT", "my-agent")
    srv = _Server()
    try:
        _announce(home, srv.port)
        _run(monkeypatch, capsys)
    finally:
        srv.close()
    assert srv.requests[0]["body"]["session_id"] == "env-session"
    assert srv.requests[0]["body"]["agent"] == "my-agent"


def test_chitchat_is_silent_no_request_no_fallback(home, monkeypatch, capsys, fallback):
    srv = _Server()
    try:
        _announce(home, srv.port)
        rc, out = _run(monkeypatch, capsys, prompt="ok díky")
    finally:
        srv.close()
    assert rc == 0 and out == ""
    assert srv.requests == [] and fallback == []


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_server_down_falls_back(home, monkeypatch, capsys, fallback):
    _announce(home, _free_port())
    t0 = time.monotonic()
    rc, out = _run(monkeypatch, capsys)
    assert rc == 0 and out == ""
    assert len(fallback) == 1
    assert time.monotonic() - t0 < 1.0
    # The fallback gets the original stdin and the same options.
    assert json.loads(fallback[0]["raw"])["prompt"] == "postgres connection pooling timeout"
    assert fallback[0]["opts"]["budget"] == 200


def test_not_configured_falls_back(home, monkeypatch, capsys, fallback):
    rc, _ = _run(monkeypatch, capsys)
    assert rc == 0 and len(fallback) == 1


def test_slow_server_times_out_then_falls_back(home, monkeypatch, capsys, fallback):
    monkeypatch.setenv("MEMEE_HOOK_TIMEOUT", "0.4")
    srv = _Server(delay=2.0)
    try:
        _announce(home, srv.port)
        t0 = time.monotonic()
        _, out = _run(monkeypatch, capsys)
        elapsed = time.monotonic() - t0
    finally:
        srv.close()
    assert out == "" and len(fallback) == 1
    assert elapsed < 1.5


@pytest.mark.parametrize("status,payload", [
    (500, {"error": "boom"}), (401, {"error": "unauthorized"}),
    (409, {"error": "different brain"}), (200, {"ok": False}), (200, {"text": 3}),
])
def test_server_errors_fall_back(home, monkeypatch, capsys, fallback, status, payload):
    srv = _Server(status=status, payload=payload)
    try:
        _announce(home, srv.port)
        _, out = _run(monkeypatch, capsys)
    finally:
        srv.close()
    assert out == "" and len(fallback) == 1


def test_other_brain_is_never_asked(home, monkeypatch, capsys, fallback):
    srv = _Server()
    try:
        _announce(home, srv.port, db="another-db-digest")
        _run(monkeypatch, capsys)
        _announce(home, srv.port, brain="work")
        _run(monkeypatch, capsys)
    finally:
        srv.close()
    assert srv.requests == [] and len(fallback) == 2


def test_state_of_a_dead_server_is_ignored(home, monkeypatch, capsys, fallback):
    srv = _Server()
    try:
        _announce(home, srv.port)
        state = json.loads((home / hc.STATE_FILENAME).read_text())
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        state["pid"] = dead.pid
        (home / hc.STATE_FILENAME).write_text(json.dumps(state))
        _run(monkeypatch, capsys)
    finally:
        srv.close()
    assert srv.requests == [] and len(fallback) == 1


def test_group_readable_token_is_refused(home, monkeypatch, capsys, fallback):
    srv = _Server()
    try:
        _announce(home, srv.port, mode=0o644)
        _run(monkeypatch, capsys)
    finally:
        srv.close()
    assert srv.requests == [] and len(fallback) == 1


def test_kill_switch_never_asks(home, monkeypatch, capsys, fallback):
    monkeypatch.setenv("MEMEE_HOOK_SERVER", "0")
    srv = _Server()
    try:
        _announce(home, srv.port)
        _run(monkeypatch, capsys)
    finally:
        srv.close()
    assert srv.requests == [] and len(fallback) == 1


def test_port_env_overrides_state(home, monkeypatch, capsys, fallback):
    srv = _Server()
    try:
        _announce(home, _free_port())
        monkeypatch.setenv("MEMEE_HOOK_PORT", str(srv.port))
        _, out = _run(monkeypatch, capsys)
    finally:
        srv.close()
    assert out.strip() == "✓ from the server" and fallback == []


def test_no_hook_payload_goes_to_the_cli(home, monkeypatch, capsys, fallback):
    srv = _Server()
    try:
        _announce(home, srv.port)
        _run(monkeypatch, capsys, payload={})
        _run(monkeypatch, capsys, args=["--project", ".", "--task", "explicit task"])
    finally:
        srv.close()
    assert srv.requests == [] and len(fallback) == 2


def test_quiet_prints_nothing(home, monkeypatch, capsys, fallback):
    monkeypatch.setenv("MEMEE_QUIET", "1")
    rc, out = _run(monkeypatch, capsys)
    assert rc == 0 and out == "" and fallback == []


def test_session_start_without_prompt_is_sent(home, monkeypatch, capsys, fallback):
    srv = _Server()
    try:
        _announce(home, srv.port)
        _run(monkeypatch, capsys, payload={"hook_event_name": "SessionStart",
                                           "session_id": "s-start", "cwd": "/tmp"})
    finally:
        srv.close()
    assert srv.requests[0]["body"]["prompt"] == ""
    assert srv.requests[0]["body"]["hook_event_name"] == "SessionStart"


# ── Subprocess: import surface, real fallback, deadline ──


def _env(tmp_path, **extra):
    env = dict(os.environ)
    for var in ("MEMEE_QUIET", "MEMEE_SESSION", "CLAUDE_SESSION_ID", "MEMEE_HOOK_PORT"):
        env.pop(var, None)
    env.update(
        PYTHONPATH=_SRC + os.pathsep + env.get("PYTHONPATH", ""),
        MEMEE_DB_PATH=str(tmp_path / "sub.db"),
        MEMEE_HOME=str(tmp_path / "memee-home"),
        HOME=str(tmp_path),
        MEMEE_TELEMETRY="0",
        **extra,
    )
    return env


_PROBE = (
    "import sys, atexit\n"
    "atexit.register(lambda: sys.stderr.write('\\nHEAVY=%s\\n' % sorted(m for m in "
    "('click','sqlalchemy','pydantic','pydantic_settings','memee.config','memee.cli') "
    "if m in sys.modules)))\n"
    "from memee.hook_client import main\n"
    "sys.exit(main(sys.argv[1:]))\n"
)


def test_import_surface_is_stdlib_only(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-c",
         "import sys, memee.hook_client; print(sorted(m for m in "
         "('click','sqlalchemy','pydantic','pydantic_settings','memee.config','memee.cli') "
         "if m in sys.modules))"],
        capture_output=True, text=True, env=_env(tmp_path), timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "[]"


def test_chitchat_run_never_imports_the_heavy_stack(tmp_path):
    payload = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s",
                          "cwd": str(tmp_path), "prompt": "stav?"})
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, "--project", str(tmp_path), "--budget", "200"],
        input=payload, capture_output=True, text=True, env=_env(tmp_path), timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""
    assert "HEAVY=[]" in proc.stderr


def test_deadline_during_shutdown_does_not_kill(tmp_path):
    # atexit runs last-in first-out: the client disarms first, then this puts
    # the default handler back, as interpreter shutdown does, and lingers.
    code = """
import atexit, signal, time
from memee import hook_client

def shutdown():
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    time.sleep(1.5)

atexit.register(shutdown)
hook_client._arm_deadline()
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          env=_env(tmp_path, MEMEE_BRIEF_HOOK_DEADLINE="1"), timeout=60)
    assert proc.returncode == 0, proc.stderr


def test_real_fallback_runs_memee_brief_in_process(tmp_path):
    payload = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s",
                          "cwd": str(tmp_path), "prompt": "postgres connection pooling timeout"})
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, "--project", str(tmp_path), "--budget", "200",
         "--format", "compact", "--fast"],
        input=payload, capture_output=True, text=True, env=_env(tmp_path, MEMEE_BRIEF_HOOK_DEADLINE="100"), timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    # No server announced: the in-process CLI ran (and opened the DB).
    assert "'memee.cli'" in proc.stderr and "'sqlalchemy'" in proc.stderr
    assert (tmp_path / "sub.db").exists()


def test_deadline_exits_silently_while_server_hangs(tmp_path):
    srv = _Server(delay=5.0)
    try:
        home = tmp_path / "memee-home"
        home.mkdir()
        env = _env(tmp_path, MEMEE_BRIEF_HOOK_DEADLINE="0.7", MEMEE_HOOK_TIMEOUT="10")
        state_db = hc.identity_for(path=env["MEMEE_DB_PATH"])
        (home / hc.STATE_FILENAME).write_text(json.dumps({
            "v": 1, "port": srv.port, "pid": 1, "db": state_db, "brain": "default"}))
        tok = home / hc.TOKEN_FILENAME
        tok.write_text(TOKEN)
        os.chmod(tok, 0o600)
        payload = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s",
                              "cwd": str(tmp_path), "prompt": "postgres connection pooling timeout"})
        t0 = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-c", _PROBE, "--project", str(tmp_path)],
            input=payload, capture_output=True, text=True, env=env, timeout=60,
        )
        elapsed = time.monotonic() - t0
    finally:
        srv.close()
    assert proc.returncode == 0
    assert proc.stdout == ""
    assert len(srv.requests) == 1
    assert elapsed < 4.0


def test_cli_deadline_keeps_an_armed_timer(monkeypatch):
    import signal

    from memee import cli as cli_mod

    if not hasattr(signal, "setitimer"):
        pytest.skip("no setitimer")
    monkeypatch.setenv("MEMEE_BRIEF_HOOK_DEADLINE", "60")
    old = signal.signal(signal.SIGALRM, lambda *a: None)
    try:
        signal.setitimer(signal.ITIMER_REAL, 3.0)
        cli_mod._arm_hook_deadline()
        remaining = signal.getitimer(signal.ITIMER_REAL)[0]
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    assert 0 < remaining <= 3.0
