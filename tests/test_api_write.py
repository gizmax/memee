"""REST write surface: auth matrix, gate verdicts, provenance, audit trail.

The GET layer in ``api_v1.py`` predates this and stays open on loopback;
these tests also assert it did not change shape when the write router was
mounted next to it.
"""

from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi", reason="needs the `api` extra")
from fastapi.testclient import TestClient  # noqa: E402

from memee.api.app import app  # noqa: E402
from memee.api.routes.api_v1 import get_db  # noqa: E402
from memee.api.routes.api_v1_write import TOKEN_ENV  # noqa: E402
from memee.storage.models import AuditEvent, Memory  # noqa: E402

TOKEN = "s3cret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

GOOD = {
    "type": "pattern",
    "title": "Always set a timeout on outbound HTTP",
    "content": (
        "WHY: a hung upstream holds a worker forever and the pool starves. "
        "WHEN: every requests/httpx call that leaves the process."
    ),
    "tags": ["python", "http"],
}


@pytest.fixture
def client(session, monkeypatch):
    """TestClient bound to the per-test DB session, with a token configured."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    app.dependency_overrides[get_db] = lambda: session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def anon_client(session, monkeypatch):
    """Same app with no MEMEE_TOKEN on the server."""
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    app.dependency_overrides[get_db] = lambda: session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _record(client, **overrides):
    payload = {**GOOD, **overrides}
    return client.post("/api/v1/memories", json=payload, headers=AUTH)


# ── auth matrix ──


class TestAuth:
    WRITES = [
        ("post", "/api/v1/memories", {"json": GOOD}),
        ("post", "/api/v1/memories/abc/validate", {"json": {}}),
        ("post", "/api/v1/memories/abc/invalidate", {"json": {"reason": "no"}}),
        ("post", "/api/v1/contexts", {"json": {"title": "t", "content": "c"}}),
        ("delete", "/api/v1/memories/abc", {}),
    ]

    @pytest.mark.parametrize("method,path,kwargs", WRITES)
    def test_no_header_is_401(self, client, method, path, kwargs):
        resp = getattr(client, method)(path, **kwargs)
        assert resp.status_code == 401
        assert "WWW-Authenticate" in resp.headers

    @pytest.mark.parametrize("method,path,kwargs", WRITES)
    def test_wrong_token_is_401(self, client, method, path, kwargs):
        resp = getattr(client, method)(
            path, headers={"Authorization": "Bearer nope"}, **kwargs
        )
        assert resp.status_code == 401

    @pytest.mark.parametrize("method,path,kwargs", WRITES)
    def test_unconfigured_server_is_403(self, anon_client, method, path, kwargs):
        """No MEMEE_TOKEN → writes are off, and the response says why."""
        resp = getattr(anon_client, method)(path, headers=AUTH, **kwargs)
        assert resp.status_code == 403
        assert "MEMEE_TOKEN" in resp.json()["detail"]

    def test_non_bearer_scheme_is_401(self, client):
        resp = client.post(
            "/api/v1/memories", json=GOOD, headers={"Authorization": f"Basic {TOKEN}"}
        )
        assert resp.status_code == 401

    def test_reads_stay_open_without_a_token(self, anon_client):
        assert anon_client.get("/api/v1/stats").status_code == 200
        assert anon_client.get("/api/v1/memories").status_code == 200

    def test_reads_stay_open_with_a_token_configured(self, client):
        assert client.get("/api/v1/projects").status_code == 200


# ── record ──


class TestRecord:
    def test_accepted_memory_is_201_and_persisted(self, client, session):
        resp = _record(client)
        assert resp.status_code == 201
        body = resp.json()
        assert body["status"] == "recorded"

        stored = session.get(Memory, body["memory"]["id"])
        assert stored is not None
        assert stored.title == GOOD["title"]
        assert stored.tags == ["python", "http"]

    def test_gate_rejects_thin_content_with_422(self, client, session):
        resp = _record(client, title="short", content="x", tags=[])
        assert resp.status_code == 422
        body = resp.json()
        assert body["status"] == "rejected"
        assert body["issues"]
        assert session.query(Memory).count() == 0

    def test_duplicate_is_merged_not_duplicated(self, client, session):
        assert _record(client).status_code == 201
        resp = _record(client)
        assert resp.status_code == 200
        assert resp.json()["status"] in ("merged", "flagged")
        assert session.query(Memory).count() == 1

    def test_authoritative_flag_survives(self, client, session):
        resp = _record(client, is_authoritative=True)
        stored = session.get(Memory, resp.json()["memory"]["id"])
        assert stored.is_authoritative is True

    def test_unknown_type_is_rejected_by_the_gate(self, client, session):
        resp = _record(client, type="banana")
        assert resp.status_code == 422
        assert session.query(Memory).count() == 0


# ── provenance + audit ──


class TestProvenance:
    def test_default_agent_is_rest(self, client, session, monkeypatch):
        monkeypatch.delenv("MEMEE_AGENT", raising=False)
        resp = _record(client)
        stored = session.get(Memory, resp.json()["memory"]["id"])
        assert stored.source_agent == "rest"

    def test_header_names_the_caller(self, client, session, monkeypatch):
        monkeypatch.delenv("MEMEE_AGENT", raising=False)
        resp = client.post(
            "/api/v1/memories",
            json=GOOD,
            headers={**AUTH, "X-Memee-Agent": "chrome-extension"},
        )
        stored = session.get(Memory, resp.json()["memory"]["id"])
        assert stored.source_agent == "chrome-extension"

    def test_session_header_is_stamped(self, client, session, monkeypatch):
        monkeypatch.delenv("MEMEE_SESSION", raising=False)
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        resp = client.post(
            "/api/v1/memories",
            json=GOOD,
            headers={**AUTH, "X-Memee-Session": "sess-42"},
        )
        stored = session.get(Memory, resp.json()["memory"]["id"])
        assert stored.source_session == "sess-42"

    def test_record_writes_an_audit_row(self, client, session):
        resp = _record(client)
        memory_id = resp.json()["memory"]["id"]
        events = (
            session.query(AuditEvent)
            .filter(AuditEvent.memory_id == memory_id)
            .all()
        )
        assert [e.action for e in events] == ["record"]
        assert events[0].client == "rest"
        assert events[0].after_hash


# ── validate / invalidate ──


class TestValidation:
    def test_validate_raises_confidence_and_audits(self, client, session):
        memory_id = _record(client).json()["memory"]["id"]
        before = session.get(Memory, memory_id).confidence_score

        resp = client.post(
            f"/api/v1/memories/{memory_id}/validate",
            json={"evidence": "shipped and held", "model": "claude-opus-5"},
            headers=AUTH,
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "validated"
        assert resp.json()["confidence"] > before

        actions = [
            e.action
            for e in session.query(AuditEvent)
            .filter(AuditEvent.memory_id == memory_id)
            .all()
        ]
        assert "validate" in actions

    def test_invalidate_lowers_confidence(self, client, session):
        memory_id = _record(client).json()["memory"]["id"]
        before = session.get(Memory, memory_id).confidence_score

        resp = client.post(
            f"/api/v1/memories/{memory_id}/invalidate",
            json={"reason": "the upstream has no timeout support"},
            headers=AUTH,
        )
        assert resp.status_code == 200
        assert resp.json()["confidence"] < before

    def test_invalidate_requires_a_reason(self, client):
        memory_id = _record(client).json()["memory"]["id"]
        resp = client.post(
            f"/api/v1/memories/{memory_id}/invalidate", json={}, headers=AUTH
        )
        assert resp.status_code == 422

    def test_short_hash_resolves(self, client, session):
        memory_id = _record(client).json()["memory"]["id"]
        resp = client.post(
            f"/api/v1/memories/{memory_id[:8]}/validate", json={}, headers=AUTH
        )
        assert resp.status_code == 200
        assert resp.json()["memory_id"] == memory_id

    def test_unknown_memory_is_404(self, client):
        resp = client.post(
            "/api/v1/memories/zzzzzzzz/validate", json={}, headers=AUTH
        )
        assert resp.status_code == 404


# ── delete / purge ──


class TestRetire:
    def test_delete_deprecates_and_keeps_the_row(self, client, session):
        memory_id = _record(client).json()["memory"]["id"]
        resp = client.delete(
            f"/api/v1/memories/{memory_id}?reason=superseded", headers=AUTH
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "deprecated"

        stored = session.get(Memory, memory_id)
        assert stored is not None
        assert stored.maturity == "deprecated"
        assert stored.deprecated_reason == "superseded"

    def test_purge_removes_the_body_and_leaves_a_tombstone(self, client, session):
        memory_id = _record(client).json()["memory"]["id"]
        resp = client.delete(f"/api/v1/memories/{memory_id}?purge=true", headers=AUTH)
        assert resp.status_code == 200
        assert resp.json()["status"] == "purged"

        assert session.get(Memory, memory_id) is None
        tombstones = (
            session.query(AuditEvent)
            .filter(
                AuditEvent.memory_id == memory_id,
                AuditEvent.action == "delete",
            )
            .all()
        )
        assert len(tombstones) == 1
        assert tombstones[0].before_hash  # proves a body existed
        assert tombstones[0].after_hash is None

    def test_purge_is_opt_in(self, client, session):
        memory_id = _record(client).json()["memory"]["id"]
        client.delete(f"/api/v1/memories/{memory_id}", headers=AUTH)
        assert session.get(Memory, memory_id) is not None


# ── contexts ──


class TestContexts:
    def test_write_context(self, client, session):
        resp = client.post(
            "/api/v1/contexts",
            json={
                "title": "half-migrated auth",
                "content": "login works, refresh token path still 500s",
                "project": "/tmp/demo",
            },
            headers={**AUTH, "X-Memee-Agent": "codex"},
        )
        assert resp.status_code == 201
        ctx = resp.json()["context"]
        assert ctx["title"] == "half-migrated auth"
        assert ctx["status"] == "open"
        assert ctx["source_agent"] == "codex"
        assert ctx["handle"].startswith("[ctx:")

    def test_context_bypasses_the_quality_gate(self, client, session):
        """Two-word title, no tags — the gate would refuse; the store must not."""
        resp = client.post(
            "/api/v1/contexts",
            json={"title": "wip", "content": "x"},
            headers=AUTH,
        )
        assert resp.status_code == 201
        assert session.query(Memory).count() == 0

    def test_empty_content_is_422(self, client):
        resp = client.post(
            "/api/v1/contexts", json={"title": "t", "content": "  "}, headers=AUTH
        )
        assert resp.status_code == 422


# ── the GET surface is untouched ──


class TestReadSurfaceIntact:
    ENDPOINTS = [
        "/api/v1/stats",
        "/api/v1/memories",
        "/api/v1/anti-patterns",
        "/api/v1/timeline",
        "/api/v1/projects",
        "/api/v1/agents",
        "/api/v1/confidence-distribution",
        "/api/v1/retrieval",
        "/api/v1/impact",
    ]

    @pytest.mark.parametrize("path", ENDPOINTS)
    def test_still_200(self, client, path):
        assert client.get(path).status_code == 200

    def test_recorded_memory_shows_up_in_the_list(self, client):
        _record(client)
        listed = client.get("/api/v1/memories").json()
        assert any(m["title"] == GOOD["title"] for m in listed)
        assert any(m["agent"] == "rest" for m in listed)

    def test_openapi_documents_both_layers(self, client):
        paths = client.get("/openapi.json").json()["paths"]
        assert "get" in paths["/api/v1/memories"]
        assert "post" in paths["/api/v1/memories"]
        assert "delete" in paths["/api/v1/memories/{memory_id}"]
        assert "post" in paths["/api/v1/contexts"]


# ── the server entrypoint (`memee api` / `python -m memee.api`) ──


class TestServerEntrypoint:
    def test_run_passes_host_and_port_to_uvicorn(self, monkeypatch):
        from memee.api import server

        captured = {}

        class FakeUvicorn:
            @staticmethod
            def run(target, **kwargs):
                captured["target"] = target
                captured.update(kwargs)

        monkeypatch.setattr(server, "_require_uvicorn", lambda: FakeUvicorn)
        server.run("127.0.0.1", 9001)

        assert captured["target"] == "memee.api.app:app"
        assert captured["host"] == "127.0.0.1"
        assert captured["port"] == 9001

    def test_off_loopback_without_a_token_is_refused(self, monkeypatch):
        from memee.api import server

        monkeypatch.delenv(TOKEN_ENV, raising=False)
        with pytest.raises(server.ApiConfigError) as exc:
            server.check_binding("0.0.0.0")
        assert TOKEN_ENV in str(exc.value)

    def test_off_loopback_allowed_with_a_token(self, monkeypatch):
        from memee.api import server

        monkeypatch.setenv(TOKEN_ENV, TOKEN)
        server.check_binding("0.0.0.0")  # does not raise

    def test_explicit_override(self, monkeypatch):
        from memee.api import server

        monkeypatch.delenv(TOKEN_ENV, raising=False)
        server.check_binding("100.64.0.1", allow_insecure=True)

    def test_module_main_parses_flags(self, monkeypatch):
        from memee.api import __main__ as api_main

        captured = {}
        monkeypatch.setattr(
            api_main, "run", lambda host, port, **kw: captured.update(
                {"host": host, "port": port, **kw}
            )
        )
        assert api_main.main(["--host", "0.0.0.0", "--port", "9999"]) == 0
        assert captured["host"] == "0.0.0.0"
        assert captured["port"] == 9999

    def test_module_main_reports_config_errors(self, monkeypatch, capsys):
        from memee.api import __main__ as api_main

        monkeypatch.delenv(TOKEN_ENV, raising=False)
        assert api_main.main(["--host", "0.0.0.0"]) == 2
        assert TOKEN_ENV in capsys.readouterr().err


def test_post_memories_refuses_hard_blocked_material(client):
    """The REST write must apply the same hard blocklist as CLI/MCP writes —
    the macOS "Send to Memee" Service posts arbitrary selected text here."""
    from memee.storage.models import Memory

    resp = client.post(
        "/api/v1/memories",
        json={
            "type": "observation",
            "title": "Travel details for the Vienna trip next week",
            "content": "My passport number is AB1234567, keep it handy for the hotel check-in.",
            "tags": ["travel"],
        },
        headers=AUTH,
    )
    assert resp.status_code == 422, resp.text
    assert "hard_blocked" in " ".join(resp.json()["issues"])
    from memee.api.routes.api_v1 import get_db
    from memee.api.app import app
    session = app.dependency_overrides[get_db]()
    assert session.query(Memory).filter(Memory.content.like("%AB1234567%")).count() == 0
