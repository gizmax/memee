"""v2.4.19 (plan 1.4) — streamable-HTTP transport for `memee serve`.

Covers the configuration surface (flags, env, bind guard) and the two
request-time guards (bearer token → 401, path secret → 404 outside the
prefix) against the real ASGI app, so no socket is opened and no
subprocess is spawned. A full MCP `initialize` round trip through the
same app proves the transport is wired, not just the middleware.
"""

from __future__ import annotations

import socket
import sys

import pytest
from click.testing import CliRunner
from starlette.testclient import TestClient

from memee import serve_http as sh
from memee.cli import cli

SECRET = "s3cret-path-token"
TOKEN = "test-token-123"


@pytest.fixture
def clean_env(monkeypatch):
    """No ambient MEMEE_TOKEN / MEMEE_PATH_SECRET from the developer's shell."""
    for var in (sh.TOKEN_ENV, sh.PATH_SECRET_ENV, sh.ALLOWED_HOSTS_ENV):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def _client(**kwargs) -> TestClient:
    """ASGI client over the streamable-HTTP app (lifespan not started).

    Both guards answer before the session manager is reached, so the
    lifespan is unnecessary for the rejection paths — and skipping it
    keeps each test independent of the manager's one-shot `run()`.
    """
    kwargs.setdefault("allowed_hosts", ["testserver"])
    return TestClient(sh.build_http_app(**kwargs))


# ── Configuration resolution ──


def test_defaults_are_loopback_and_stable_port():
    assert sh.DEFAULT_HOST == "127.0.0.1"
    assert sh.DEFAULT_PORT == 7877
    assert sh.mcp_path() == "/mcp"


def test_path_secret_moves_the_endpoint():
    assert sh.mcp_path(SECRET) == f"/{SECRET}/mcp"


def test_token_and_secret_read_from_env(clean_env):
    clean_env.setenv(sh.TOKEN_ENV, "env-token")
    clean_env.setenv(sh.PATH_SECRET_ENV, "env-secret-value")
    assert sh.resolve_token() == "env-token"
    assert sh.resolve_path_secret() == "env-secret-value"
    # An explicit flag beats the environment.
    assert sh.resolve_token("flag-token") == "flag-token"
    assert sh.resolve_path_secret("flag-secret-value") == "flag-secret-value"


@pytest.mark.parametrize("bad", ["short", "has/slash-in-it", "has space here", "a" * 200])
def test_path_secret_rejects_unusable_values(clean_env, bad):
    with pytest.raises(sh.TransportConfigError):
        sh.resolve_path_secret(bad)


def test_allowlist_includes_bind_host_and_env_extras(clean_env):
    allowed = sh.resolve_allowed_hosts("100.64.0.1", 7877, "myhost.example.ts.net")
    assert "100.64.0.1:7877" in allowed
    assert "myhost.example.ts.net:*" in allowed
    assert "127.0.0.1:*" in allowed
    # Star switches DNS-rebinding protection off entirely.
    assert sh.resolve_allowed_hosts("1.2.3.4", 7877, "*") is None


# ── Bind guard: the auth matrix ──


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
@pytest.mark.parametrize(
    "token,secret", [("", ""), (TOKEN, ""), ("", SECRET), (TOKEN, SECRET)]
)
def test_loopback_binds_always_allowed(host, token, secret):
    sh.check_bind(host, token, secret)  # no raise


@pytest.mark.parametrize("host", ["0.0.0.0", "100.64.0.1", "192.168.1.10"])
def test_external_bind_without_auth_is_refused(host):
    with pytest.raises(sh.TransportConfigError) as exc:
        sh.check_bind(host, "", "")
    assert sh.TOKEN_ENV in str(exc.value)


@pytest.mark.parametrize("token,secret", [(TOKEN, ""), ("", SECRET), (TOKEN, SECRET)])
def test_external_bind_with_either_guard_is_allowed(token, secret):
    sh.check_bind("100.64.0.1", token, secret)  # no raise


def test_serve_http_refuses_to_start_on_external_bind(clean_env, monkeypatch):
    """The refusal happens before uvicorn is touched."""
    started = []
    monkeypatch.setattr(
        "uvicorn.run", lambda *a, **k: started.append(True)
    )
    with pytest.raises(sh.TransportConfigError):
        sh.serve_http(host="0.0.0.0", port=7877, banner=False)
    assert not started


# ── Startup banner: says whether, never what ──


def test_banner_reports_guards_without_leaking_values():
    line = sh.describe_startup(
        transport="http", host="127.0.0.1", port=7877,
        token=TOKEN, path_secret=SECRET,
    )
    assert "transport=http" in line
    assert "bind=127.0.0.1:7877" in line
    assert "token=yes" in line and "path-secret=yes" in line
    assert TOKEN not in line
    assert SECRET not in line

    plain = sh.describe_startup(
        transport="http", host="127.0.0.1", port=7877, token="", path_secret="",
    )
    assert "token=no" in plain and "path-secret=no" in plain
    assert sh.describe_startup(
        transport="stdio", host="", port=0, token="", path_secret="",
    ) == "[memee] transport=stdio"


# ── Request-time guards ──


def test_missing_bearer_token_is_401(clean_env):
    resp = _client(token=TOKEN).post("/mcp", json={})
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"].startswith("Bearer")
    assert resp.json()["error"] == "unauthorized"


def test_wrong_bearer_token_is_401(clean_env):
    resp = _client(token=TOKEN).post(
        "/mcp", json={}, headers={"Authorization": "Bearer wrong"}
    )
    assert resp.status_code == 401


def test_non_bearer_scheme_is_401(clean_env):
    resp = _client(token=TOKEN).post(
        "/mcp", json={}, headers={"Authorization": f"Basic {TOKEN}"}
    )
    assert resp.status_code == 401


def test_non_ascii_bearer_falls_through_not_500(clean_env):
    """A credential with a latin-1 byte 0x80-0xFF must reject cleanly, not blow
    up hmac.compare_digest with a TypeError (which surfaced as a 500)."""
    import asyncio

    mw = sh.BearerAuthMiddleware(lambda *a, **k: None, token=TOKEN)
    scope = {
        "type": "http",
        "headers": [(b"authorization", b"Bearer \xe9\xe9")],  # non-ASCII bytes
    }
    assert asyncio.run(mw._authorized(scope)) is False


def test_no_token_configured_means_no_auth_wrapper(clean_env):
    """Loopback default: no token, no auth middleware in the stack at all."""
    assert not isinstance(sh.build_http_app(token=""), sh.BearerAuthMiddleware)
    assert isinstance(sh.build_http_app(token=TOKEN), sh.BearerAuthMiddleware)


def test_path_secret_404s_everything_outside_the_prefix(clean_env):
    client = _client(token="", path_secret=SECRET)
    assert client.post("/mcp", json={}).status_code == 404
    assert client.get("/").status_code == 404
    assert client.post("/wrong-secret-value/mcp", json={}).status_code == 404


def test_path_secret_and_token_combine(clean_env):
    """Wrong path 404s even with a valid token; right path still needs one."""
    client = _client(token=TOKEN, path_secret=SECRET)
    assert client.post(
        "/mcp", json={}, headers={"Authorization": f"Bearer {TOKEN}"}
    ).status_code == 404
    assert client.post(f"/{SECRET}/mcp", json={}).status_code == 401


def test_authorized_initialize_round_trip(clean_env):
    """The real MCP handshake succeeds through token + path secret."""
    app = sh.build_http_app(
        token=TOKEN, path_secret=SECRET, allowed_hosts=["testserver"]
    )
    with TestClient(app) as client:
        resp = client.post(
            f"/{SECRET}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-client", "version": "1.0"},
                },
            },
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Accept": "application/json, text/event-stream",
            },
        )
    assert resp.status_code == 200
    assert resp.headers.get("mcp-session-id")
    assert '"serverInfo"' in resp.text and '"memee"' in resp.text


def test_unknown_host_header_is_rejected_by_dns_rebinding_guard(clean_env):
    """The library's Host allowlist stays on for hosts we did not allow."""
    app = sh.build_http_app(token="", allowed_hosts=["127.0.0.1:*"])
    with TestClient(app) as client:  # TestClient sends Host: testserver
        resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            headers={"Accept": "application/json, text/event-stream"},
        )
    assert resp.status_code == 421


# ── CLI surface ──


def test_serve_defaults_to_stdio(monkeypatch, clean_env):
    """Backwards compatible: bare `memee serve` still runs stdio."""
    calls = {}
    import memee.mcp_server as ms

    monkeypatch.setattr(
        ms.mcp, "run", lambda transport="stdio", **kw: calls.setdefault("t", transport)
    )
    monkeypatch.setattr(sh, "serve_http", lambda **kw: calls.setdefault("http", kw))

    result = CliRunner().invoke(cli, ["serve"])
    assert result.exit_code == 0, result.output
    assert calls == {"t": "stdio"}


def test_serve_http_passes_flags_through(monkeypatch, clean_env):
    calls = {}
    monkeypatch.setattr(sh, "serve_http", lambda **kw: calls.update(kw))

    result = CliRunner().invoke(
        cli,
        ["serve", "--transport", "http", "--host", "127.0.0.1",
         "--port", "7999", "--path-secret", SECRET],
    )
    assert result.exit_code == 0, result.output
    assert calls["host"] == "127.0.0.1"
    assert calls["port"] == 7999
    assert calls["path_secret"] == SECRET


def test_serve_http_reports_refusal_as_cli_error(monkeypatch, clean_env):
    """The bind guard surfaces as a clean CLI error, not a traceback."""
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)

    result = CliRunner().invoke(
        cli, ["serve", "--transport", "http", "--host", "0.0.0.0"]
    )
    assert result.exit_code != 0
    assert "requires authentication" in result.output


# ── Port-in-use guard: no crash-looping into uvicorn's bare OSError ───────


@pytest.fixture
def _bound_port():
    """A real listening socket on an ephemeral loopback port, for testing
    the pre-flight probe against an actual "address in use" condition."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        yield s.getsockname()[1]
    finally:
        s.close()


def test_port_in_use_detects_a_live_listener(_bound_port):
    assert sh._port_in_use("127.0.0.1", _bound_port) is True


def test_port_in_use_is_false_once_released(_bound_port):
    port = _bound_port
    assert sh._port_in_use("127.0.0.1", port) is True
    # (fixture teardown closes the socket after the test — check a
    # separately-released one here instead of relying on teardown order)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    free_port = s.getsockname()[1]
    s.close()
    assert sh._port_in_use("127.0.0.1", free_port) is False


def test_serve_http_refuses_a_busy_port_with_a_clear_message(clean_env, _bound_port):
    with pytest.raises(sh.PortInUseError) as exc:
        sh.serve_http(host="127.0.0.1", port=_bound_port, banner=False)
    assert str(_bound_port) in str(exc.value)
    assert "already in use" in str(exc.value)


def test_serve_http_busy_port_never_touches_uvicorn(clean_env, monkeypatch, _bound_port):
    started = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: started.append(True))
    with pytest.raises(sh.PortInUseError):
        sh.serve_http(host="127.0.0.1", port=_bound_port, banner=False)
    assert not started


def test_port_in_use_error_is_a_transport_config_error(_bound_port):
    """The CLI's existing `except TransportConfigError` around serve_http
    already turns this into a clean click error — no new wiring needed."""
    assert issubclass(sh.PortInUseError, sh.TransportConfigError)


def test_serve_http_port_guard_reported_as_cli_error(monkeypatch, clean_env, _bound_port):
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)

    result = CliRunner().invoke(
        cli, ["serve", "--transport", "http", "--port", str(_bound_port)]
    )
    assert result.exit_code != 0
    assert "already in use" in result.output


# ── Owner code: never printed to a non-TTY (launchd's redirected log) ─────


def _no_op_serve(monkeypatch):
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)
    monkeypatch.setattr(sh, "_port_in_use", lambda host, port: False)


def test_owner_code_printed_when_stdout_is_interactive(monkeypatch, clean_env, capsys):
    _no_op_serve(monkeypatch)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("memee.oauth.ensure_owner_code", lambda: "OWNERCODE123")

    sh.serve_http(host="127.0.0.1", port=18877, public_url="https://host.ts.net")
    err = capsys.readouterr().err
    assert "OWNERCODE123" in err


def test_owner_code_hidden_when_stdout_is_not_a_tty(monkeypatch, clean_env, capsys):
    """The 2026-09 incident: a launchd-run instance's stdout is a plain
    file (connector.log), and a crash loop reprinted the owner code into
    it on every restart. Not a TTY → no code, just a pointer."""
    _no_op_serve(monkeypatch)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr("memee.oauth.ensure_owner_code", lambda: "OWNERCODE123")

    sh.serve_http(host="127.0.0.1", port=18878, public_url="https://host.ts.net")
    err = capsys.readouterr().err
    assert "OWNERCODE123" not in err
    assert "memee connector code" in err


def test_owner_code_isatty_probe_failure_is_safe(monkeypatch, clean_env, capsys):
    """A broken/exotic stdout must never crash the server startup."""
    _no_op_serve(monkeypatch)

    def _boom():
        raise RuntimeError("no isatty here")

    monkeypatch.setattr(sys.stdout, "isatty", _boom)
    monkeypatch.setattr("memee.oauth.ensure_owner_code", lambda: "OWNERCODE123")

    sh.serve_http(host="127.0.0.1", port=18879, public_url="https://host.ts.net")
    err = capsys.readouterr().err
    assert "OWNERCODE123" not in err  # treated as non-interactive, not a crash


def test_serve_http_rotates_the_connector_log_on_start(monkeypatch, clean_env):
    """`connector.log` hygiene runs at every http start, not just
    `connector up` — a manual `memee serve --transport http` restart
    should shrink an oversized log too."""
    _no_op_serve(monkeypatch)
    calls = {"ensure": 0, "rotate": 0}
    monkeypatch.setattr(
        "memee.connector.ensure_log_permissions",
        lambda: calls.__setitem__("ensure", calls["ensure"] + 1),
    )
    monkeypatch.setattr(
        "memee.connector.rotate_log_if_needed",
        lambda: calls.__setitem__("rotate", calls["rotate"] + 1),
    )

    sh.serve_http(host="127.0.0.1", port=18881, banner=False)
    assert calls == {"ensure": 1, "rotate": 1}


def test_serve_http_log_hygiene_failure_does_not_block_startup(monkeypatch, clean_env):
    _no_op_serve(monkeypatch)
    monkeypatch.setattr(
        "memee.connector.ensure_log_permissions",
        lambda: (_ for _ in ()).throw(RuntimeError("disk full")),
    )
    sh.serve_http(host="127.0.0.1", port=18882, banner=False)  # must not raise


def test_no_owner_code_line_at_all_without_oauth(monkeypatch, clean_env, capsys):
    _no_op_serve(monkeypatch)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    sh.serve_http(host="127.0.0.1", port=18880)  # no public_url → OAuth off
    err = capsys.readouterr().err
    assert "owner code" not in err.lower()
