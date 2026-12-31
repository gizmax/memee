"""The LLM client against real HTTP: fallback, per-endpoint keys, probe.

Every other suite monkeypatches ``chat_completion`` / ``call_llm``; this one
runs the real stdlib client against throwaway ``http.server`` instances on
127.0.0.1, so what goes over the wire (URL, model, ``Authorization``) is
actually observed. No request leaves loopback.

A non-loopback URL is needed for the oMLX-key tests; ``resolve_api_key`` is
called directly there (or the request target is a closed loopback port that
never reaches anything), so nothing is ever sent off the machine.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from memee.engine import llm_extract, session_llm
from memee.engine.llm_extract import Endpoint, LLMError, probe_endpoint, resolve_api_key
from memee.storage.models import SessionLearnQueue


class FakeLLM:
    """One fake OpenAI-compatible server. Records every request."""

    def __init__(self, *, models=("m",), completion_status=200, models_status=200,
                 reply='{"items": []}', sleeping=None):
        self.sleeping = sleeping  # None = a server without the route
        self.models = list(models)
        self.completion_status = completion_status
        self.models_status = models_status
        self.reply = reply
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # keep pytest output clean
                pass

            def _record(self, body=None):
                outer.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": body,
                })

            def _send(self, status, payload):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._record()
                if self.path == "/is_sleeping" and outer.sleeping is not None:
                    self._send(200, {"is_sleeping": outer.sleeping})
                elif self.path.endswith("/models") and outer.models_status == 200:
                    self._send(200, {"data": [{"id": m} for m in outer.models]})
                else:
                    self._send(outer.models_status if outer.models_status != 200 else 404,
                               {"error": "nope"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                self._record(body)
                if outer.completion_status != 200:
                    self._send(outer.completion_status, {"error": "boom"})
                    return
                self._send(200, {"choices": [{"message": {"content": outer.reply}}]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def posts(self):
        return [r for r in self.requests if r["method"] == "POST"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def servers():
    made: list[FakeLLM] = []

    def make(**kw) -> FakeLLM:
        s = FakeLLM(**kw)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


@pytest.fixture
def no_omlx(tmp_path, monkeypatch):
    """A home dir with no oMLX settings, and no global key configured."""
    from memee.config import settings

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "session_llm_api_key", "")
    monkeypatch.setattr(settings, "session_llm_fallback_api_key", "")
    monkeypatch.setattr(settings, "session_llm_fallback_model", "")
    return tmp_path


def _omlx_home(home: Path, key="omlx-secret-key"):
    (home / ".omlx").mkdir(parents=True, exist_ok=True)
    (home / ".omlx" / "settings.json").write_text(json.dumps({"auth": {"api_key": key}}))


def _closed_port_url() -> str:
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}/v1"


# ── Fallback: own model, own key ─────────────────────────────────────────


def test_fallback_gets_its_own_model_and_authorization(servers, no_omlx, monkeypatch):
    from memee.config import settings

    primary = servers(models=["ornith"], completion_status=500)
    fallback = servers(models=["laguna"])
    monkeypatch.setattr(settings, "session_llm_base_url", primary.url)
    monkeypatch.setattr(settings, "session_llm_model", "ornith")
    monkeypatch.setattr(settings, "session_llm_api_key", "primary-key")
    monkeypatch.setattr(settings, "session_llm_fallback_base_url", fallback.url)
    monkeypatch.setattr(settings, "session_llm_fallback_model", "laguna")
    monkeypatch.setattr(settings, "session_llm_fallback_api_key", "fallback-key")

    reply = session_llm.call_llm([{"role": "user", "content": "hi"}], timeout=5)
    assert reply == '{"items": []}'

    p_posts, f_posts = primary.posts(), fallback.posts()
    # A non-last endpoint gets one attempt, not two.
    assert len(p_posts) == 1
    assert p_posts[0]["body"]["model"] == "ornith"
    assert p_posts[0]["auth"] == "Bearer primary-key"
    assert len(f_posts) == 1
    assert f_posts[0]["body"]["model"] == "laguna"
    assert f_posts[0]["auth"] == "Bearer fallback-key"


def test_fallback_without_its_own_key_never_receives_the_primary_key(
    servers, no_omlx, monkeypatch,
):
    from memee.config import settings

    primary = servers(completion_status=500)
    fallback = servers()
    monkeypatch.setattr(settings, "session_llm_base_url", primary.url)
    monkeypatch.setattr(settings, "session_llm_api_key", "primary-key")
    monkeypatch.setattr(settings, "session_llm_fallback_base_url", fallback.url)

    session_llm.call_llm([{"role": "user", "content": "hi"}], timeout=5)
    assert fallback.posts()[0]["auth"] is None


def test_both_endpoints_down_raises_with_both_reasons(servers, no_omlx, monkeypatch):
    from memee.config import settings

    a = servers(completion_status=500)
    b = servers(completion_status=503)
    monkeypatch.setattr(settings, "session_llm_base_url", a.url)
    monkeypatch.setattr(settings, "session_llm_fallback_base_url", b.url)
    monkeypatch.setattr(llm_extract.time, "sleep", lambda s: None)
    with pytest.raises(LLMError) as exc:
        session_llm.call_llm([{"role": "user", "content": "hi"}], timeout=5)
    assert "primary=" in str(exc.value) and "fallback=" in str(exc.value)
    # Last endpoint keeps its single retry.
    assert len(b.posts()) == 2


def test_fallback_model_defaults_to_importer_model_when_it_is_the_importer_endpoint(
    no_omlx, monkeypatch,
):
    from memee.config import settings

    monkeypatch.setattr(settings, "session_llm_base_url", "http://127.0.0.1:1/v1")
    monkeypatch.setattr(settings, "session_llm_model", "ornith")
    monkeypatch.setattr(settings, "llm_base_url", "http://127.0.0.1:2/v1")
    monkeypatch.setattr(settings, "llm_model", "laguna")
    monkeypatch.setattr(settings, "session_llm_fallback_base_url", "http://127.0.0.1:2/v1/")
    eps = session_llm.configured_endpoints()
    assert [e.model for e in eps] == ["ornith", "laguna"]
    assert "topsecret" not in repr(Endpoint("http://x/v1", "m", "topsecret"))


# ── oMLX key stays on loopback ───────────────────────────────────────────


def test_omlx_key_is_only_resolved_for_loopback(no_omlx):
    _omlx_home(no_omlx)
    assert resolve_api_key(None, "http://127.0.0.1:8000/v1") == "omlx-secret-key"
    assert resolve_api_key(None, "http://localhost:8000/v1") == "omlx-secret-key"
    assert resolve_api_key(None, "http://[::1]:8000/v1") == "omlx-secret-key"
    for remote in (
        "http://100.64.0.1:18000/v1",
        "http://gpu-box.example.ts.net:4000/v1",
        "https://api.example.com/v1",
        "http://10.0.0.5/v1",
        "not a url",
    ):
        assert resolve_api_key(None, remote) == "", remote
    assert resolve_api_key("explicit", "http://100.64.0.1/v1") == "explicit"


def test_non_loopback_endpoint_carries_no_omlx_key(no_omlx, monkeypatch):
    from memee.config import settings

    _omlx_home(no_omlx)
    monkeypatch.setattr(settings, "session_llm_base_url", "http://100.64.0.1:18000/v1")
    monkeypatch.setattr(settings, "session_llm_fallback_base_url", "http://127.0.0.1:8000/v1")
    p, f = session_llm.configured_endpoints()
    assert p.api_key == ""
    assert f.api_key == "omlx-secret-key"


def test_chat_completion_sends_omlx_key_to_loopback_only(servers, no_omlx, monkeypatch):
    _omlx_home(no_omlx)
    srv = servers()
    llm_extract.chat_completion(
        [{"role": "user", "content": "hi"}], base_url=srv.url, model="m",
        timeout=5, retries=0,
    )
    assert srv.posts()[0]["auth"] == "Bearer omlx-secret-key"

    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["auth"] = req.get_header("Authorization")
        raise OSError("not sending anywhere")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with pytest.raises(LLMError):
        llm_extract.chat_completion(
            [{"role": "user", "content": "hi"}], base_url="http://100.64.0.1:18000/v1",
            model="m", timeout=1, retries=0,
        )
    assert "auth" in captured and captured["auth"] is None


# ── The probe ────────────────────────────────────────────────────────────


def test_probe_uses_models_with_the_endpoint_key(servers):
    srv = servers(models=["ornith", "other"])
    ok = probe_endpoint(Endpoint(srv.url, "ornith", "k1"), timeout=5)
    assert ok
    assert srv.requests == [
        {"method": "GET", "path": path, "auth": "Bearer k1", "body": None}
        for path in ("/v1/models", "/is_sleeping")]


def test_probe_fails_when_the_model_is_not_served(servers):
    srv = servers(models=["laguna"])
    res = probe_endpoint(Endpoint(srv.url, "ornith"), timeout=5)
    assert not res and "not served" in res.reason
    assert srv.posts() == []


def test_probe_falls_back_to_a_completion_without_models(servers):
    srv = servers(models_status=404)
    assert probe_endpoint(Endpoint(srv.url, "m"), timeout=5)
    assert len(srv.posts()) == 1


def test_probe_of_a_dead_port_is_false_and_fast():
    res = probe_endpoint(Endpoint(_closed_port_url(), "m"), timeout=2)
    assert not res and "unreachable" in res.reason


def test_a_sleeping_server_hands_over_to_the_fallback(servers, no_omlx, monkeypatch):
    from memee.config import settings
    from memee.engine.scope_label import live_endpoint

    first, second = servers(models=("m",), sleeping=True), servers(models=("m",))
    monkeypatch.setattr(settings, "session_llm_base_url", first.url)
    monkeypatch.setattr(settings, "session_llm_model", "m")
    monkeypatch.setattr(settings, "session_llm_fallback_base_url", second.url)
    monkeypatch.setattr(settings, "session_llm_fallback_model", "m")
    assert probe_endpoint(Endpoint(first.url, "m"), timeout=5).reason == "asleep"
    assert live_endpoint().base_url == second.url
    assert session_llm.endpoint_alive().base_url == second.url
    assert not first.posts()  # it was never asked to answer
    first.sleeping = False
    assert live_endpoint().base_url == first.url


def test_health_check_passes_the_key(servers, no_omlx):
    srv = servers(models=["m"])
    assert llm_extract.health_check(base_url=srv.url, model="m", api_key="hk")
    assert srv.requests[0]["auth"] == "Bearer hk"


# ── drain_if_alive: queue first, one probe, pinned endpoint ──────────────


def _line(role: str, text, **extra) -> str:
    payload = {"type": role, "message": {"role": role, "content": text}}
    payload.update(extra)
    return json.dumps(payload)


def _queue(session, tmp_path, n):
    for i in range(n):
        p = tmp_path / f"t{i}.jsonl"
        p.write_text("\n".join([
            _line("user", f"Set up the deploy pipeline number {i} for the uploader.",
                  sessionId=f"s{i}", cwd=str(tmp_path)),
            _line("assistant", [{"type": "text", "text": "Configured the pipeline to deploy on push."}]),
            _line("user", "Looks good, ship it once staging is green for a while."),
            _line("assistant", [{"type": "text", "text": "Done. Prod deploy now gates on staging health."}]),
        ]) + "\n", encoding="utf-8")
        session_llm.enqueue_session(
            session, session_id=f"s{i}", transcript_path=str(p), cwd="/proj/endpoints",
        )


def test_empty_queue_means_zero_http_requests(session, servers, no_omlx, monkeypatch):
    from memee.config import settings

    srv = servers()
    monkeypatch.setattr(settings, "session_llm_base_url", srv.url)
    report = session_llm.drain_if_alive(session, until_empty=True)
    assert report["queue_empty"] and report["processed"] == 0
    assert srv.requests == []


def test_dead_primary_is_probed_once_for_the_whole_drain(
    session, servers, no_omlx, tmp_path, monkeypatch,
):
    from memee.config import settings

    primary = servers(models=["ornith"], completion_status=500, models_status=503)
    fallback = servers(models=["laguna"])
    monkeypatch.setattr(settings, "session_llm_base_url", primary.url)
    monkeypatch.setattr(settings, "session_llm_model", "ornith")
    monkeypatch.setattr(settings, "session_llm_fallback_base_url", fallback.url)
    monkeypatch.setattr(settings, "session_llm_fallback_model", "laguna")
    _queue(session, tmp_path, 5)

    report = session_llm.drain_if_alive(session, until_empty=True, concurrency=2)
    assert report["processed"] == 5
    assert report["endpoint"]["role"] == "fallback"
    assert len(primary.requests) == 1  # the single probe
    assert {p["body"]["model"] for p in fallback.posts()} == {"laguna"}
    assert len(fallback.posts()) == 5


def test_all_endpoints_down_burns_no_attempts(session, no_omlx, tmp_path, monkeypatch):
    from memee.config import settings

    monkeypatch.setattr(settings, "session_llm_base_url", _closed_port_url())
    monkeypatch.setattr(settings, "session_llm_fallback_base_url", "")
    _queue(session, tmp_path, 2)
    report = session_llm.drain_if_alive(session, until_empty=True)
    assert report["endpoint_down"] and report["processed"] == 0
    assert report["probe"] and "unreachable" in report["probe"][0]
    assert all(r.attempts == 0 for r in session.query(SessionLearnQueue).all())


def test_circuit_breaker_stops_when_a_whole_batch_fails(session, tmp_path, monkeypatch):
    _queue(session, tmp_path, 8)
    calls = []

    def down(*a, **k):
        calls.append(1)
        raise LLMError("connection reset")

    monkeypatch.setattr(session_llm, "call_llm", down)
    report = session_llm.drain(session, until_empty=True, concurrency=1)
    # One batch (workers * 2 = 2 rows), then stop.
    assert report["retried"] == 2 and len(calls) == 2


def test_cli_drain_log_lines_are_timestamped(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from memee.cli import cli

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        session_llm, "drain_if_alive", lambda db, **kw: {"queue_empty": True, "processed": 0},
    )
    out = CliRunner().invoke(cli, ["learn", "--drain", "--until-empty"]).output
    line = [ln for ln in out.splitlines() if "session-llm drain" in ln][-1]
    stamp = datetime.fromisoformat(line.split(" ", 1)[0])
    assert "queue empty" in line
    assert stamp.tzinfo is not None
    assert datetime.now(timezone.utc) >= stamp


def test_extraction_does_not_think_unless_asked(tmp_path, monkeypatch):
    import json

    from memee.engine import session_llm

    f = tmp_path / "s.jsonl"
    f.write_text("\n".join(json.dumps({"type": r, "message": {"role": r, "content": t}}) for r, t in (
        ("user", "No, never deploy on a Friday evening."), ("assistant", "Understood, moved to Monday."))))
    seen = []
    monkeypatch.setattr(session_llm, "call_llm",
                        lambda *a, **k: seen.append(k["think"]) or '{"items": []}')
    spec = session_llm._JobSpec("s", str(f), "", "")
    kw = dict(base_url=None, fallback_base_url=None, model=None, timeout=None)
    session_llm._extract_one(spec, **kw)
    monkeypatch.setenv("MEMEE_SESSION_LLM_THINK", "1")
    session_llm._extract_one(spec, **kw)
    assert seen == [False, True]
