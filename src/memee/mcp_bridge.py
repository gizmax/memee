"""``memee serve`` (stdio) as a thin pipe to the server already running.

Every MCP client starts its own ``memee serve``. Each copy imports the whole
stack and loads its own embedding model, and they compete for one SQLite
write lock. When ``memee serve --transport http`` runs on this machine for
the same brain, the stdio process relays instead: stdin lines go to the
server's ``/_local/mcp``, replies come back on stdout. Clients need no change.

Stdlib only, so a relay costs a few MB. The route has the hook endpoint's
guards (loopback peer and Host, no proxy or browser headers, the per-start
token of ``~/.memee/hook-token``). ``MEMEE_MCP_SHARED=0`` turns relaying off.

A restarted server forgets its sessions and mints a new token; the relay
then repeats the client's own ``initialize`` once and resends the message.
A request the server may already have executed is never sent twice.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import time

from memee import hook_client

LOCAL_MCP_PATH = "/_local/mcp"
CWD_HEADER = "x-memee-cwd"
AGENT_HEADER = "x-memee-agent"
SESSION_HEADER = "x-memee-session"
PARENT_HEADER = "x-memee-parent"

CONNECT_TIMEOUT = 5.0
#: How long a restarting server may take to come back.
RECONNECT_SECONDS = 60.0


class _NotSent(Exception):
    """The request certainly did not reach a handler; resending is safe."""


def shared_enabled() -> bool:
    return os.environ.get("MEMEE_MCP_SHARED", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _header_value(value: str) -> str:
    from urllib.parse import quote

    return quote(value or "", safe="/:._-~ ")


class Bridge:
    def __init__(self, stdin=None, stdout=None) -> None:
        self._in = stdin or sys.stdin.buffer
        self._out = stdout or sys.stdout.buffer
        self._write_lock = threading.Lock()
        self._session_lock = threading.Lock()
        self._session = ""
        self._generation = 0
        self._protocol = ""
        self._initialize: dict | None = None
        self._identity = self._identity_headers()

    @staticmethod
    def _identity_headers() -> dict[str, str]:
        from memee.provenance import (
            client_from_parent_process,
            current_agent,
            current_session,
        )

        try:
            cwd = os.getcwd()
        except OSError:
            cwd = ""
        values = {
            CWD_HEADER: cwd, AGENT_HEADER: current_agent(""),
            SESSION_HEADER: current_session(),
            PARENT_HEADER: client_from_parent_process(),
        }
        return {k: _header_value(v) for k, v in values.items() if v}

    def _emit(self, data: bytes) -> None:
        line = b" ".join(data.splitlines()).strip()
        if line:
            with self._write_lock:
                self._out.write(line + b"\n")
                self._out.flush()

    def _open(self, method: str, body: bytes | None, session: str):
        target = hook_client._server_target()
        if target is None:
            raise _NotSent("no running server for this brain")
        port, token = target
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=CONNECT_TIMEOUT)
        try:
            conn.connect()
        except OSError as exc:
            raise _NotSent(str(exc)) from exc
        conn.sock.settimeout(None)
        headers = {
            **self._identity,
            "Host": f"127.0.0.1:{port}",
            hook_client.TOKEN_HEADER: token,
            "Accept": "application/json, text/event-stream",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        if session:
            headers["Mcp-Session-Id"] = session
        if self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        conn.request(method, LOCAL_MCP_PATH, body=body, headers=headers)
        resp = conn.getresponse()
        if resp.status in (401, 404):
            # Refused by the guard or an unknown session: nothing ran.
            resp.read()
            conn.close()
            raise _NotSent(f"HTTP {resp.status}")
        return conn, resp

    def _relay(self, resp, sink) -> None:
        """Hand every JSON-RPC message of a response to ``sink``."""
        if "text/event-stream" not in (resp.getheader("content-type") or ""):
            data = resp.read()
            if data.strip():
                sink(data)
            return
        parts: list[bytes] = []
        for raw in resp:
            line = raw.rstrip(b"\r\n")
            if line.startswith(b"data:"):
                parts.append(line[5:].lstrip())
            elif not line and parts:
                sink(b"\n".join(parts))
                parts = []
        if parts:
            sink(b"\n".join(parts))

    def _handshake(self, message: dict, sink) -> None:
        """Send ``initialize`` and adopt the session it opens."""
        self._protocol = ""
        conn, resp = self._open("POST", json.dumps(message).encode(), "")
        try:
            session = resp.getheader("mcp-session-id") or ""

            def adopt(data: bytes) -> None:
                try:
                    result = json.loads(data).get("result") or {}
                    self._protocol = str(result.get("protocolVersion") or "")
                except (ValueError, AttributeError):
                    pass
                sink(data)

            self._relay(resp, adopt)
        finally:
            conn.close()
        self._session = session
        self._generation += 1
        threading.Thread(
            target=self._listen, args=(session, self._generation), daemon=True
        ).start()

    def _renew(self, seen: int) -> None:
        """Reopen the session after a server restart (once for all threads)."""
        with self._session_lock:
            if self._generation != seen or self._initialize is None:
                return
            deadline = time.monotonic() + RECONNECT_SECONDS
            while True:
                try:
                    self._handshake(self._initialize, lambda _data: None)
                    break
                except (_NotSent, OSError, http.client.HTTPException):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(1.0)
            note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            conn, resp = self._open("POST", json.dumps(note).encode(), self._session)
            resp.read()
            conn.close()

    def _listen(self, session: str, generation: int) -> None:
        """Server-initiated messages (``roots/list``) arrive on a GET stream."""
        while generation == self._generation:
            try:
                conn, resp = self._open("GET", None, session)
                try:
                    if resp.status != 200:
                        return
                    self._relay(resp, self._emit)
                finally:
                    conn.close()
            except (_NotSent, OSError, http.client.HTTPException):
                return
            time.sleep(1.0)

    def _send(self, message) -> None:
        body = json.dumps(message).encode()
        is_request = isinstance(message, dict) and "id" in message and "method" in message
        try:
            for attempt in (0, 1):
                seen = self._generation
                try:
                    conn, resp = self._open("POST", body, self._session)
                except _NotSent:
                    if attempt:
                        raise
                    self._renew(seen)
                    continue
                try:
                    self._relay(resp, self._emit)
                finally:
                    conn.close()
                return
        except Exception as exc:
            if is_request:
                self._emit(json.dumps({
                    "jsonrpc": "2.0", "id": message["id"],
                    "error": {"code": -32000,
                              "message": f"Memee server unavailable: {exc}"},
                }).encode())

    def run(self) -> None:
        workers: list[threading.Thread] = []
        for raw in self._in:
            if not raw.strip():
                continue
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            method = message.get("method") if isinstance(message, dict) else None
            if method == "initialize":
                self._initialize = message
                try:
                    with self._session_lock:
                        self._handshake(message, self._emit)
                except Exception as exc:
                    self._emit(json.dumps({
                        "jsonrpc": "2.0", "id": message.get("id"),
                        "error": {"code": -32000,
                                  "message": f"Memee server unavailable: {exc}"},
                    }).encode())
            elif method == "notifications/initialized":
                self._send(message)  # ordered: later requests depend on it
            else:
                worker = threading.Thread(target=self._send, args=(message,), daemon=True)
                worker.start()
                workers = [w for w in workers if w.is_alive()] + [worker]
        for worker in workers:
            worker.join(timeout=30)
        if self._session:
            try:
                conn, resp = self._open("DELETE", None, self._session)
                self._generation += 1
                resp.read()
                conn.close()
            except Exception:
                pass


def server_supports_bridge() -> bool:
    """A server for this brain runs here and has the local MCP route."""
    target = hook_client._server_target()
    if target is None:
        return False
    port, token = target
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=CONNECT_TIMEOUT)
        conn.request("OPTIONS", LOCAL_MCP_PATH, headers={
            "Host": f"127.0.0.1:{port}", hook_client.TOKEN_HEADER: token,
        })
        status = conn.getresponse().status
        conn.close()
        return status == 204
    except (OSError, http.client.HTTPException):
        return False


def run_if_shared() -> bool:
    """Relay stdio to the shared server; ``False`` when there is none."""
    if not shared_enabled() or not server_supports_bridge():
        return False
    Bridge().run()
    return True
