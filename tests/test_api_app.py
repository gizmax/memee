"""REST surface for the native desktop app: profile, episodes, realm filter.

These endpoints back the Swift client's read/write of the F2 profile and
episodic timeline and the F1 realm-filtered memory list. Auth follows the
same rule as the rest of the write surface (``MEMEE_TOKEN`` bearer on writes,
GET open on loopback); CORS is asserted so a localhost webview can actually
reach the API.
"""

from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi", reason="needs the `api` extra")
from fastapi.testclient import TestClient  # noqa: E402

from memee.api.app import app  # noqa: E402
from memee.api.routes.api_v1 import get_db  # noqa: E402
from memee.api.routes.api_v1_write import TOKEN_ENV  # noqa: E402
from memee.storage.models import Memory  # noqa: E402

TOKEN = "s3cret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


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


def _add_memory(session, *, realm="professional", sensitivity="internal", title=None):
    m = Memory(
        type="pattern",
        title=title or f"A {realm} memory worth keeping around",
        content=(
            "WHY: it documents a real decision. WHEN: whenever this comes up "
            "again in a future task."
        ),
        tags=["python"],
        realm=realm,
        sensitivity=sensitivity,
        source_agent="rest",
    )
    session.add(m)
    session.commit()
    return m


# ── profile ──


class TestProfile:
    def test_get_profile_returns_facts(self, client, session):
        from memee.engine.profile import set_fact

        set_fact(session, "name", "Tom", pinned=True, source="test")
        set_fact(session, "editor", "neovim", source="test")

        resp = client.get("/api/v1/profile")
        assert resp.status_code == 200
        facts = resp.json()
        topics = {f["topic"] for f in facts}
        assert topics == {"name", "editor"}
        # pinned sorts first
        assert facts[0]["topic"] == "name"
        assert facts[0]["pinned"] is True
        assert "content" in facts[0] and "updated_at" in facts[0]

    def test_post_profile_creates_and_upserts(self, client, session):
        resp = client.post(
            "/api/v1/profile",
            json={"topic": "role", "content": "Founder", "pinned": True},
            headers=AUTH,
        )
        assert resp.status_code == 201
        assert resp.json()["status"] == "set"
        assert resp.json()["fact"]["topic"] == "role"
        assert resp.json()["fact"]["pinned"] is True

        # re-posting the same topic overwrites in place
        resp = client.post(
            "/api/v1/profile",
            json={"topic": "role", "content": "CEO"},
            headers=AUTH,
        )
        assert resp.status_code == 201
        listed = client.get("/api/v1/profile").json()
        roles = [f for f in listed if f["topic"] == "role"]
        assert len(roles) == 1
        assert roles[0]["content"] == "CEO"

    def test_post_profile_hard_block_is_422(self, client):
        resp = client.post(
            "/api/v1/profile",
            json={"topic": "passport", "content": "passport number 12345678"},
            headers=AUTH,
        )
        assert resp.status_code == 422
        assert "hard_blocked" in resp.json()["detail"]

    def test_delete_profile_fact(self, client, session):
        client.post(
            "/api/v1/profile",
            json={"topic": "editor", "content": "neovim"},
            headers=AUTH,
        )
        resp = client.delete("/api/v1/profile/editor", headers=AUTH)
        assert resp.status_code == 200
        assert resp.json()["status"] == "removed"
        assert all(f["topic"] != "editor" for f in client.get("/api/v1/profile").json())

    def test_delete_unknown_topic_is_404(self, client):
        resp = client.delete("/api/v1/profile/nope", headers=AUTH)
        assert resp.status_code == 404


# ── episodes ──


class TestEpisodes:
    def test_get_episodes_returns_professional_by_default(self, client, session):
        from memee.engine.episodes import record_episode

        record_episode(session, "Shipped the release", "went out clean", realm="professional")
        resp = client.get("/api/v1/episodes")
        assert resp.status_code == 200
        eps = resp.json()
        assert len(eps) == 1
        e = eps[0]
        assert set(e) >= {"id", "title", "summary", "project", "outcome", "realm", "occurred_at"}
        assert e["title"] == "Shipped the release"
        assert e["realm"] == "professional"

    def test_personal_episode_hidden_by_default_shown_on_opt_in(self, client, session):
        from memee.engine.episodes import record_episode

        record_episode(session, "Dinner with family", "nice evening", realm="personal")
        assert client.get("/api/v1/episodes").json() == []
        shown = client.get("/api/v1/episodes?include_personal=true").json()
        assert len(shown) == 1
        assert shown[0]["realm"] == "personal"

    def test_explicit_non_personal_realm_is_honoured(self, client, session):
        from memee.engine.episodes import record_episode

        record_episode(session, "Dinner with family", realm="personal")
        record_episode(session, "Shipped the release", realm="professional")
        shown = client.get("/api/v1/episodes?realm=professional").json()
        assert [e["realm"] for e in shown] == ["professional"]

    def test_realm_personal_is_refused_without_the_opt_in(self, client, session):
        """MEDIUM-3: ``realm=`` must not be a way around ``include_personal``.

        ``timeline`` honours an explicit realm verbatim — correct for the
        owner's CLI — so an unauthenticated loopback GET could ask for
        ``realm=personal`` and read the private timeline while
        ``include_personal`` was still false.
        """
        from memee.engine.episodes import record_episode

        record_episode(session, "Dinner with family", "wife and kids", realm="personal")

        denied = client.get("/api/v1/episodes?realm=personal")
        assert denied.status_code == 400
        assert "include_personal" in denied.json()["detail"]

        allowed = client.get("/api/v1/episodes?realm=personal&include_personal=true")
        assert allowed.status_code == 200
        assert [e["realm"] for e in allowed.json()] == ["personal"]

    def test_shared_read_redacts_pii_the_row_legitimately_stores(self, client, session):
        """HIGH-2: an episode keeps its owner's PII; the REST read must not."""
        from memee.engine.episodes import record_episode, timeline

        record_episode(
            session,
            "Booking confirmed with hotel@example.com",
            "they replied from reception@grandhotel.cz",
            realm="professional",
        )
        # Owner-local read (what ``memee timeline`` renders) keeps the address.
        assert "hotel@example.com" in timeline(session)[0].title

        shown = client.get("/api/v1/episodes").json()
        assert len(shown) == 1
        assert "hotel@example.com" not in shown[0]["title"]
        assert "[REDACTED]" in shown[0]["title"]
        assert "grandhotel.cz" not in shown[0]["summary"]

    def test_secret_tier_episode_is_withheld_from_the_rest_read(self, client, session):
        """A payment card classifies ``secret`` — that row never leaves at all."""
        from memee.engine.episodes import record_episode

        ep = record_episode(
            session,
            "Paid the invoice",
            "card 4111 1111 1111 1111 went through",
            realm="professional",
        )
        assert ep.sensitivity == "secret"
        assert client.get("/api/v1/episodes").json() == []

    def test_post_episode_records(self, client, session):
        resp = client.post(
            "/api/v1/episodes",
            json={"title": "Kicked off the migration", "summary": "auth first", "realm": "professional"},
            headers=AUTH,
        )
        assert resp.status_code == 201
        assert resp.json()["status"] == "recorded"
        assert resp.json()["episode"]["title"] == "Kicked off the migration"
        assert client.get("/api/v1/episodes").json()[0]["title"] == "Kicked off the migration"

    def test_post_episode_hard_block_is_422(self, client):
        resp = client.post(
            "/api/v1/episodes",
            json={"title": "Filed the form", "summary": "social security number 123-45-6789"},
            headers=AUTH,
        )
        assert resp.status_code == 422


# ── memories realm filter ──


class TestMemoriesRealmFilter:
    def test_personal_hidden_by_default(self, client, session):
        _add_memory(session, realm="professional", title="Prof memory one two three")
        _add_memory(session, realm="personal", title="Personal memory one two three")
        titles = {m["title"] for m in client.get("/api/v1/memories").json()}
        assert "Prof memory one two three" in titles
        assert "Personal memory one two three" not in titles

    def test_personal_shown_with_include_personal(self, client, session):
        _add_memory(session, realm="personal", title="Personal memory one two three")
        titles = {
            m["title"]
            for m in client.get("/api/v1/memories?include_personal=true").json()
        }
        assert "Personal memory one two three" in titles

    def test_explicit_realm_filter(self, client, session):
        _add_memory(session, realm="professional", title="Prof memory one two three")
        _add_memory(session, realm="personal", title="Personal memory one two three")
        realms = {m["realm"] for m in client.get("/api/v1/memories?realm=personal").json()}
        assert realms == {"personal"}

    def test_serialization_carries_realm_and_sensitivity(self, client, session):
        _add_memory(session, realm="professional", sensitivity="internal")
        m = client.get("/api/v1/memories").json()[0]
        assert m["realm"] == "professional"
        assert m["sensitivity"] == "internal"
        assert "confidence_score" in m and "source_agent" in m
        assert "updated_at" in m
        # backward-compat keys survive
        assert "confidence" in m and "agent" in m


class TestMemoriesScopeFilter:
    """REST reads must not leak staged or other-brain rows (loop iter 5, agent O)."""

    def test_staged_memory_is_hidden(self, client, session):
        from memee.storage.staging import STATUS_STAGED

        _add_memory(session, title="Active memory in circulation now")
        staged = Memory(
            type="pattern", title="A staged draft not yet circulating",
            content="WHY: still cooking. WHEN: later.", tags=["python"],
            status=STATUS_STAGED, source_agent="rest",
        )
        session.add(staged)
        session.commit()
        titles = {m["title"] for m in client.get("/api/v1/memories").json()}
        assert "Active memory in circulation now" in titles
        assert "A staged draft not yet circulating" not in titles, "staged row leaked"

    def test_other_brain_memory_is_hidden(self, client, session, monkeypatch):
        from memee.storage.brains import ensure_brain

        monkeypatch.delenv("MEMEE_BRAIN", raising=False)  # default brain active
        ensure_brain(session, "other")
        session.commit()
        _add_memory(session, title="Default brain memory here now")
        other = Memory(
            type="pattern", title="Other brain memory here now",
            content="WHY: separate namespace. WHEN: later.", tags=["python"],
            brain_id="other", source_agent="rest",
        )
        session.add(other)
        session.commit()
        titles = {m["title"] for m in client.get("/api/v1/memories").json()}
        assert "Default brain memory here now" in titles
        assert "Other brain memory here now" not in titles, "cross-brain row leaked"

    def test_read_limit_is_clamped(self, client, session):
        _add_memory(session, title="One memory that exists here")
        # A negative limit is unbounded in SQLite — must be clamped, not 500/crash.
        r = client.get("/api/v1/memories?limit=-1")
        assert r.status_code == 200
        assert isinstance(r.json(), list)


# ── project memories ──


def _add_project(session, *, name="Contoso Brand", stack=None, tags=None):
    from memee.storage.models import Organization, Project

    org = session.query(Organization).first()
    if org is None:
        org = Organization(name="acme")
        session.add(org)
        session.commit()
    p = Project(
        organization_id=org.id,
        name=name,
        path=f"/tmp/{name.replace(' ', '_')}",
        stack=stack or [],
        tags=tags or [],
    )
    session.add(p)
    session.commit()
    return p


def _link(session, project, memory):
    from memee.storage.models import ProjectMemory

    session.add(ProjectMemory(project_id=project.id, memory_id=memory.id))
    session.commit()


class TestProjectMemories:
    def test_returns_linked_memories(self, client, session):
        p = _add_project(session, name="Contoso Brand", stack=["python", "fastapi"])
        m1 = _add_memory(session, title="Brand memory one two three")
        m2 = _add_memory(session, title="Brand memory four five six")
        _add_memory(session, title="Unlinked memory seven eight nine")
        _link(session, p, m1)
        _link(session, p, m2)

        # 8-char prefix (what /projects hands the app) resolves.
        pid = p.id[:8]
        resp = client.get(f"/api/v1/projects/{pid}/memories")
        assert resp.status_code == 200
        titles = {m["title"] for m in resp.json()}
        assert titles == {
            "Brand memory one two three",
            "Brand memory four five six",
        }
        # rows carry the same shape as /memories
        row = resp.json()[0]
        assert {"id", "title", "realm", "confidence_score", "tags"} <= set(row)

    def test_full_uuid_also_resolves(self, client, session):
        p = _add_project(session, name="Sandcastle")
        m = _add_memory(session, title="Sandcastle memory one two three")
        _link(session, p, m)
        resp = client.get(f"/api/v1/projects/{p.id}/memories")
        assert resp.status_code == 200
        assert len(resp.json()) == 1

    def test_unknown_project_is_404(self, client, session):
        resp = client.get("/api/v1/projects/deadbeef/memories")
        assert resp.status_code == 404

    def test_empty_project_returns_empty_list(self, client, session):
        p = _add_project(session, name="Empty Project")
        resp = client.get(f"/api/v1/projects/{p.id[:8]}/memories")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_reads_stay_open_without_token(self, anon_client, session):
        p = _add_project(session, name="Anon Project")
        assert (
            anon_client.get(f"/api/v1/projects/{p.id[:8]}/memories").status_code == 200
        )


class TestProjectsList:
    def test_hides_empty_projects(self, client, session):
        full = _add_project(session, name="Has Memories")
        _add_project(session, name="Empty One")  # zero linked memories
        m = _add_memory(session, title="A linked memory one two three")
        _link(session, full, m)

        rows = client.get("/api/v1/projects").json()
        names = {r["name"] for r in rows}
        assert "Has Memories" in names
        assert "Empty One" not in names           # empty → omitted
        assert all(r["memories"] > 0 for r in rows)

    def test_sorted_by_memory_count_desc(self, client, session):
        big = _add_project(session, name="Big Project")
        small = _add_project(session, name="Small Project")
        for i in range(3):
            mm = _add_memory(session, title=f"Big memory number {i} aaa bbb")
            _link(session, big, mm)
        _link(session, small, _add_memory(session, title="Small memory one two three"))

        rows = client.get("/api/v1/projects").json()
        ordered = [r["name"] for r in rows]
        assert ordered.index("Big Project") < ordered.index("Small Project")


# ── clients dashboard ──


class TestClients:
    def test_shape_and_loopback(self, client):
        resp = client.get("/api/v1/clients")
        assert resp.status_code == 200
        body = resp.json()
        assert "clients" in body and isinstance(body["clients"], list)
        # detect_ai_tools always returns the known tool registry
        assert len(body["clients"]) >= 1
        row = body["clients"][0]
        assert set(row) == {"name", "detected", "configured"}
        assert isinstance(row["name"], str)
        assert isinstance(row["detected"], bool)
        assert isinstance(row["configured"], bool)

    def test_open_without_token(self, anon_client):
        assert anon_client.get("/api/v1/clients").status_code == 200


# ── realms summary ──


class TestRealmsSummary:
    def test_summary_counts(self, client, session):
        _add_memory(session, realm="professional", title="Prof memory one two three")
        _add_memory(session, realm="personal", title="Personal memory one two three")
        _add_memory(session, realm="project", title="Project memory one two three")
        resp = client.get("/api/v1/realms/summary")
        assert resp.status_code == 200
        body = resp.json()
        assert body["professional"] == 1
        assert body["personal"] == 1
        assert body["project"] == 1
        assert body["total"] == 3
        assert "edition" in body


# ── auth matrix for the new writes ──


class TestNewWriteAuth:
    WRITES = [
        ("post", "/api/v1/profile", {"json": {"topic": "x", "content": "y"}}),
        ("delete", "/api/v1/profile/x", {}),
        ("post", "/api/v1/episodes", {"json": {"title": "did a thing"}}),
    ]

    @pytest.mark.parametrize("method,path,kwargs", WRITES)
    def test_no_header_is_401(self, client, method, path, kwargs):
        resp = getattr(client, method)(path, **kwargs)
        assert resp.status_code == 401
        assert "WWW-Authenticate" in resp.headers

    @pytest.mark.parametrize("method,path,kwargs", WRITES)
    def test_unconfigured_server_is_403(self, anon_client, method, path, kwargs):
        resp = getattr(anon_client, method)(path, headers=AUTH, **kwargs)
        assert resp.status_code == 403
        assert "MEMEE_TOKEN" in resp.json()["detail"]

    def test_reads_stay_open_without_a_token(self, anon_client):
        assert anon_client.get("/api/v1/profile").status_code == 200
        assert anon_client.get("/api/v1/episodes").status_code == 200
        assert anon_client.get("/api/v1/realms/summary").status_code == 200


# ── CORS ──


class TestCors:
    def test_preflight_from_localhost_webview(self, client):
        resp = client.options(
            "/api/v1/memories",
            headers={
                "Origin": "http://localhost:1420",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp.status_code == 200
        assert resp.headers["access-control-allow-origin"] == "http://localhost:1420"

    def test_preflight_from_tauri_scheme(self, client):
        resp = client.options(
            "/api/v1/profile",
            headers={
                "Origin": "tauri://localhost",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert resp.status_code == 200
        assert resp.headers["access-control-allow-origin"] == "tauri://localhost"

    def test_actual_get_echoes_origin(self, client):
        resp = client.get("/api/v1/memories", headers={"Origin": "http://127.0.0.1:5173"})
        assert resp.status_code == 200
        assert resp.headers["access-control-allow-origin"] == "http://127.0.0.1:5173"

    def test_foreign_origin_is_not_allowed(self, client):
        resp = client.get("/api/v1/memories", headers={"Origin": "https://evil.example.com"})
        assert resp.status_code == 200
        assert "access-control-allow-origin" not in resp.headers


class TestAdoption:
    def test_reports_per_agent_reads_and_acceptance(self, client, session, monkeypatch):
        from memee.engine.telemetry import (
            mark_event_accepted,
            record_briefing_event,
            record_search_event,
        )
        # monkeypatch so neither var leaks into later modules (gigacorp disables
        # telemetry to run fast — a leaked MEMEE_TELEMETRY=1 would swamp it).
        monkeypatch.setenv("MEMEE_TELEMETRY", "1")
        monkeypatch.setenv("MEMEE_AGENT", "codex-cli")

        m = _add_memory(session, title="Timeout on outbound HTTP calls")
        record_briefing_event(session, "write the uploader", 3)
        eid = record_search_event(session, "timeout", [{"memory": m}], 4.0)
        mark_event_accepted(session, eid, m.id, position=0)

        body = client.get("/api/v1/adoption").json()
        rows = body["agents"]
        codex = next(r for r in rows if r["agent"] == "codex-cli")
        assert codex["briefs"] == 1
        assert codex["searches"] == 1
        assert codex["used"] == 1
        assert codex["reads"] == 2
        assert codex["acceptance"] == 1.0
        # An accepted search is proven use; nothing here is blanket credit.
        assert codex["proven"] == 1
        assert body["usage"]["proven"] == 1
        assert body["usage"]["credited"] == 0
        assert body["usage"]["by_kind"]["accepted"] == 1

    def test_reads_stay_open_without_token(self, anon_client, session):
        assert anon_client.get("/api/v1/adoption").status_code == 200
