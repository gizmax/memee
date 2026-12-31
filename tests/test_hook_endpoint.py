"""The local hook-brief endpoint: every guard, the happy path, the files.

The route returns memory content, so it must answer only this machine's
user: loopback peer AND loopback Host AND no proxy/forwarding header AND no
browser header AND JSON AND the hook token. A request relayed by a tunnel
(Funnel) arrives from 127.0.0.1 with the public Host and must never get
through; neither the MCP bearer token nor OAuth may open it, and its token
must open nothing else.
"""

from __future__ import annotations

import json
import os
import stat

import pytest
from starlette.testclient import TestClient

from memee import config
from memee import hook_client as hc
from memee import hook_endpoint as he
from memee import serve_http as sh
from memee.storage.database import get_engine, get_session, init_db
from memee.storage.models import MaturityLevel, Memory, MemoryType, SearchEvent

HOOK_TOKEN = "hook-token-for-tests-0123456789"
MCP_TOKEN = "mcp-bearer-token-for-tests"
BASE = "http://127.0.0.1:7877"
LOCAL = ("127.0.0.1", 50000)



@pytest.fixture(autouse=True)
def _telemetry_on(monkeypatch):
    """These tests assert on recorded briefing events. Other test modules
    switch telemetry off process-wide at import (``os.environ.setdefault``),
    so pin it on here instead of inheriting whatever ran before."""
    monkeypatch.setenv("MEMEE_TELEMETRY", "1")

@pytest.fixture
def brain(tmp_path, monkeypatch):
    for var in ("MEMEE_TOKEN", "MEMEE_PATH_SECRET", "MEMEE_PUBLIC_URL",
                "MEMEE_ALLOWED_HOSTS", "MEMEE_SESSION", "CLAUDE_SESSION_ID",
                "MEMEE_AGENT", "MEMEE_QUIET", "MEMEE_BRAIN", "MEMEE_DATABASE_URL"):
        monkeypatch.delenv(var, raising=False)
    db = tmp_path / "hook.db"
    monkeypatch.setattr(config.settings, "db_path", db)
    monkeypatch.setenv("MEMEE_DB_PATH", str(db))
    monkeypatch.setenv("MEMEE_HOME", str(tmp_path / "memee-home"))
    monkeypatch.setenv("MEMEE_BRIEF_SEMANTIC_MIN", "0")
    monkeypatch.setenv("MEMEE_RERANK", "0")
    engine = init_db(get_engine(db))
    monkeypatch.setattr(he, "_engine", engine)
    s = get_session(engine)
    s.add(Memory(
        type=MemoryType.PATTERN.value,
        title="Postgres connection pooling needs a pool timeout",
        content="Set pool_timeout on the postgres connection pool or requests hang.",
        tags=["postgres", "pooling"], confidence_score=0.8,
        maturity=MaturityLevel.VALIDATED.value,
    ))
    s.commit()
    yield {"engine": engine, "session": s, "project": str(tmp_path)}
    s.close()


def _client(*, client=LOCAL, **kw) -> TestClient:
    kw.setdefault("hook_token", HOOK_TOKEN)
    kw.setdefault("allowed_hosts", None)
    return TestClient(sh.build_http_app(**kw), base_url=BASE, client=client)


def _body(brain, prompt="postgres connection pooling timeout", **over):
    body = {
        "v": 1, "prompt": prompt, "project": brain["project"],
        "session_id": "sess-hook-1", "hook_event_name": "UserPromptSubmit",
        "budget": 200, "format": "compact", "agent": "claude-code-hook",
        "db": hc.client_db_identity(), "brain": hc.brain_identity(),
    }
    body.update(over)
    return body


def _headers(**extra):
    h = {"content-type": "application/json", hc.TOKEN_HEADER: HOOK_TOKEN}
    h.update(extra)
    return h


def _post(client, body, headers=None):
    return client.post(he.HOOK_PATH, content=json.dumps(body),
                       headers=_headers() if headers is None else headers)


def _briefing_events(session):
    session.expire_all()
    return session.query(SearchEvent).filter(SearchEvent.ranker_version == "briefing").all()


# ── Happy path + bookkeeping parity ──


def test_brief_comes_back_with_hook_bookkeeping(brain, monkeypatch):
    # The server's own environment must not relabel the hook's reads.
    monkeypatch.setenv("MEMEE_AGENT", "server-process")
    monkeypatch.setenv("MEMEE_SESSION", "server-session")
    r = _post(_client(), _body(brain))
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    assert "Postgres connection pooling" in data["text"]
    events = _briefing_events(brain["session"])
    assert len(events) == 1
    assert events[0].actor_agent == "claude-code-hook"
    assert events[0].session_id == "sess-hook-1"
    assert events[0].query_text == "postgres connection pooling timeout"


def test_chitchat_is_silent_and_records_nothing(brain):
    r = _post(_client(), _body(brain, prompt="ok díky"))
    assert r.status_code == 200
    assert r.json() == {"ok": True, "text": ""}
    assert _briefing_events(brain["session"]) == []


def test_different_brain_is_409(brain):
    r = _post(_client(), _body(brain, db="not-this-db"))
    assert r.status_code == 409
    r = _post(_client(), {**_body(brain), "brain": "other-brain"})
    assert r.status_code == 409
    assert _briefing_events(brain["session"]) == []


# ── Rejections: tunnel-shaped (404), browser (403), protocol, token ──


def test_non_loopback_peer_is_404(brain):
    r = _post(_client(client=("100.64.0.7", 41000)), _body(brain))
    assert r.status_code == 404


@pytest.mark.parametrize("host", [
    "box.tailnet-1234.ts.net", "example.com", "127.0.0.1.evil.example",
    "localhost.evil.example:7877", "localhost:abc", "[::1]x", "",
])
def test_public_or_odd_host_is_404(brain, host):
    r = _post(_client(), _body(brain), headers=_headers(host=host))
    assert r.status_code == 404


@pytest.mark.parametrize("host", ["127.0.0.1:7877", "localhost:7877", "[::1]:7877", "localhost"])
def test_loopback_host_forms_are_accepted(brain, host):
    r = _post(_client(), _body(brain), headers=_headers(host=host))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("header", [
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "forwarded",
    "x-real-ip", "via", "tailscale-user-login", "tailscale-funnel-request",
])
def test_proxy_headers_are_404(brain, header):
    r = _post(_client(), _body(brain), headers=_headers(**{header: "1"}))
    assert r.status_code == 404
    assert _briefing_events(brain["session"]) == []


@pytest.mark.parametrize("header,value", [
    ("origin", "http://127.0.0.1:7877"), ("origin", "null"),
    ("referer", "http://127.0.0.1:7877/"), ("sec-fetch-site", "same-origin"),
    ("sec-fetch-mode", "cors"),
])
def test_browser_headers_are_403(brain, header, value):
    r = _post(_client(), _body(brain), headers=_headers(**{header: value}))
    assert r.status_code == 403


def test_get_is_405(brain):
    r = _client().get(he.HOOK_PATH, headers=_headers())
    assert r.status_code == 405


def test_non_json_content_type_is_415(brain):
    h = _headers(**{"content-type": "text/plain"})
    r = _post(_client(), _body(brain), headers=h)
    assert r.status_code == 415


def test_missing_token_is_401(brain):
    r = _post(_client(), _body(brain), headers={"content-type": "application/json"})
    assert r.status_code == 401


def test_wrong_token_is_401(brain):
    r = _post(_client(), _body(brain), headers=_headers(**{hc.TOKEN_HEADER: "nope"}))
    assert r.status_code == 401


def test_non_ascii_token_is_401_not_500(brain):
    raw = [(b"content-type", b"application/json"), (hc.TOKEN_HEADER.encode(), "žluť".encode("utf-8"))]
    scope = {"type": "http", "method": "POST", "client": LOCAL,
             "headers": [(b"host", b"127.0.0.1:7877"), *raw]}
    assert he.check_request(scope, HOOK_TOKEN) == (401, "unauthorized")


def test_duplicate_or_missing_host_is_404():
    base = [(b"content-type", b"application/json"), (hc.TOKEN_HEADER.encode(), HOOK_TOKEN.encode())]
    two = {"type": "http", "method": "POST", "client": LOCAL,
           "headers": [(b"host", b"127.0.0.1:7877"), (b"host", b"box.ts.net"), *base]}
    none = {"type": "http", "method": "POST", "client": LOCAL, "headers": base}
    assert he.check_request(two, HOOK_TOKEN) == (404, "not found")
    assert he.check_request(none, HOOK_TOKEN) == (404, "not found")
    ok = {"type": "http", "method": "POST", "client": LOCAL,
          "headers": [(b"host", b"127.0.0.1:7877"), *base]}
    assert he.check_request(ok, HOOK_TOKEN) is None


def test_mcp_bearer_token_does_not_open_the_hook_route(brain):
    h = {"content-type": "application/json", "authorization": f"Bearer {MCP_TOKEN}"}
    r = _post(_client(token=MCP_TOKEN), _body(brain), headers=h)
    assert r.status_code == 401


def test_hook_token_does_not_open_mcp(brain):
    client = _client(token=MCP_TOKEN)
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                    headers=_headers())
    assert r.status_code == 401


def test_oversize_body_is_413(brain):
    big = _body(brain, prompt="x " * (he.MAX_BODY_BYTES // 2 + 10))
    r = _post(_client(), big)
    assert r.status_code == 413


def test_route_absent_without_a_hook_token(brain):
    r = _post(_client(hook_token=""), _body(brain))
    assert r.status_code == 404


def test_tunnel_shaped_request_with_valid_token_still_refused(brain):
    """What a Funnel relay looks like: loopback peer, public Host, forwarding."""
    h = _headers(host="box.tailnet-1234.ts.net", **{"x-forwarded-for": "203.0.113.9"})
    r = _post(_client(public_url="https://box.tailnet-1234.ts.net",
                      oauth_provider=None), _body(brain), headers=h)
    assert r.status_code == 404
    assert _briefing_events(brain["session"]) == []


# ── Files: token + state ──


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_token_file_is_0600_and_fresh_each_start(brain):
    first = he.ensure_token()
    assert _mode(hc.token_path()) == 0o600
    second = he.ensure_token()
    assert first != second
    assert hc.token_path().read_text().strip() == second


def test_state_file_is_0600_and_names_this_brain(brain):
    path = he.write_state("127.0.0.1", 7999)
    assert _mode(path) == 0o600
    state = json.loads(path.read_text())
    assert state["port"] == 7999 and state["pid"] == os.getpid()
    assert state["db"] == hc.client_db_identity()
    assert state["brain"] == "default"
    # The DB path itself is never written, only its digest.
    assert str(config.settings.db_path) not in path.read_text()
    he.remove_state()
    assert not path.exists()


def test_remove_state_leaves_another_servers_file(brain):
    path = he.write_state("127.0.0.1", 7999)
    data = json.loads(path.read_text())
    data["pid"] = os.getpid() + 100000
    path.write_text(json.dumps(data))
    he.remove_state()
    assert path.exists()


def test_serve_http_mounts_and_announces_on_loopback(brain, monkeypatch):
    seen = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **k: seen.update(app=app, state=hc.state_path().exists()))
    monkeypatch.setattr(sh, "_port_in_use", lambda h, p: False)
    sh.serve_http(host="127.0.0.1", port=7999, banner=False)
    assert seen["state"] is True
    assert _mode(hc.token_path()) == 0o600
    paths = [getattr(r, "path", None) for r in seen["app"].router.routes]
    assert he.HOOK_PATH in paths
    assert not hc.state_path().exists()  # removed when uvicorn returned


def test_serve_http_skips_the_route_on_a_network_bind(brain, monkeypatch):
    seen = {}
    monkeypatch.setenv("MEMEE_TOKEN", MCP_TOKEN)
    monkeypatch.setattr("uvicorn.run", lambda app, **k: seen.update(app=app))
    monkeypatch.setattr(sh, "_port_in_use", lambda h, p: False)
    sh.serve_http(host="100.64.0.10", port=7999, banner=False)
    app = seen["app"]
    inner = getattr(app, "app", app)  # unwrap the bearer middleware
    paths = [getattr(r, "path", None) for r in inner.router.routes]
    assert he.HOOK_PATH not in paths
    assert not hc.state_path().exists()
    assert not hc.token_path().exists()


def test_kill_switch_disables_the_route(brain, monkeypatch):
    seen = {}
    monkeypatch.setenv("MEMEE_HOOK_ENDPOINT", "0")
    monkeypatch.setattr("uvicorn.run", lambda app, **k: seen.update(app=app))
    monkeypatch.setattr(sh, "_port_in_use", lambda h, p: False)
    sh.serve_http(host="127.0.0.1", port=7999, banner=False)
    paths = [getattr(r, "path", None) for r in seen["app"].router.routes]
    assert he.HOOK_PATH not in paths
