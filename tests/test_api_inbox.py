"""The Inbox — the app's daily loop over the staging pen, plus today's question.

Every assertion here is one of two shapes: *the Inbox shows exactly the pen
and nothing else*, and *keep / drop leave the same trail ``memee stage
commit`` / ``memee stage drop`` would* (status, revision, audit).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

fastapi = pytest.importorskip("fastapi", reason="needs the `api` extra")
from fastapi.testclient import TestClient  # noqa: E402

from memee.api.app import app  # noqa: E402
from memee.api.routes.api_v1 import get_db  # noqa: E402
from memee.api.routes.api_v1_write import TOKEN_ENV  # noqa: E402
from memee.storage.audit import ACTION_DELETE, ACTION_PROMOTE_STAGED  # noqa: E402
from memee.storage.brains import active_brain, ensure_brain  # noqa: E402
from memee.storage.models import (  # noqa: E402
    AuditEvent,
    MaturityLevel,
    Memory,
    MemoryConnection,
    MemoryRevision,
    MemoryType,
)
from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED, active_memories  # noqa: E402

TOKEN = "s3cret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def _interview_env(monkeypatch):
    monkeypatch.delenv("MEMEE_INTERVIEW", raising=False)
    monkeypatch.delenv("MEMEE_INTERVIEW_MAX_PER_DAY", raising=False)
    monkeypatch.delenv("MEMEE_QUIET", raising=False)


@pytest.fixture
def client(session, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    app.dependency_overrides[get_db] = lambda: session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def anon_client(session, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    app.dependency_overrides[get_db] = lambda: session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _memory(session, *, staged=True, title="A staged lesson worth reviewing",
            realm="professional", agent="sync:claude-ai", brain_id=None,
            created_at=None, tags=None):
    m = Memory(
        type=MemoryType.LESSON.value,
        title=title,
        content="WHY: it came out of a real conversation. WHEN: next time it comes up.",
        tags=tags if tags is not None else ["review"],
        realm=realm,
        sensitivity="internal",
        source_agent=agent,
        status=STATUS_STAGED if staged else STATUS_ACTIVE,
    )
    if brain_id:
        m.brain_id = brain_id
    if created_at:
        m.created_at = created_at
    session.add(m)
    session.commit()
    return m


def _audit(session, action, memory_id):
    return (
        session.query(AuditEvent)
        .filter(AuditEvent.action == action, AuditEvent.memory_id == memory_id)
        .all()
    )


# ── list ──


class TestList:
    def test_shows_staged_only_never_live(self, client, session):
        live = _memory(session, staged=False, title="A live memory already in use")
        staged = _memory(session, title="A staged lesson worth reviewing")

        resp = client.get("/api/v1/inbox")
        assert resp.status_code == 200
        data = resp.json()
        ids = {i["id"] for i in data["items"]}
        assert staged.id in ids
        assert live.id not in ids
        assert data["count"] == 1

        item = data["items"][0]
        assert set(item) >= {
            "id", "title", "content", "type", "realm", "sensitivity",
            "tags", "source_agent", "source", "created_at",
        }
        assert item["source"] == "claude-ai"
        assert item["content"].startswith("WHY:")

    def test_newest_first(self, client, session):
        now = datetime.now(timezone.utc)
        old = _memory(session, title="Older staged lesson number one",
                      created_at=now - timedelta(hours=5))
        new = _memory(session, title="Newer staged lesson number two",
                      created_at=now - timedelta(minutes=5))
        items = client.get("/api/v1/inbox").json()["items"]
        assert [i["id"] for i in items] == [new.id, old.id]

    def test_personal_hidden_without_opt_in(self, client, session):
        personal = _memory(session, title="A personal staged note about home",
                           realm="personal")
        _memory(session, title="A professional staged lesson")

        data = client.get("/api/v1/inbox").json()
        assert personal.id not in {i["id"] for i in data["items"]}
        assert data["count"] == 1

        data = client.get("/api/v1/inbox", params={"include_personal": "true"}).json()
        assert personal.id in {i["id"] for i in data["items"]}
        assert data["count"] == 2

    def test_source_from_import_agent_and_tag(self, client, session):
        _memory(session, title="Imported from a Claude export file", agent="import:claude")
        _memory(session, title="Imported from Claude Code transcripts",
                agent="import:claude-code")
        _memory(session, title="Tagged with a source tag only", agent="rest",
                tags=["source:claude-ai"])
        by_title = {i["title"]: i["source"] for i in client.get("/api/v1/inbox").json()["items"]}
        assert by_title["Imported from a Claude export file"] == "claude-export"
        assert by_title["Imported from Claude Code transcripts"] == "claude-code"
        assert by_title["Tagged with a source tag only"] == "claude-ai"


# ── keep ──


class TestKeep:
    def test_keep_promotes_with_audit(self, client, session):
        m = _memory(session)
        resp = client.post(f"/api/v1/inbox/{m.id}/keep", headers=AUTH)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "kept"
        assert body["edited"] is False

        session.expire_all()
        assert session.get(Memory, m.id).status == STATUS_ACTIVE
        assert m.id in {r.id for r in active_memories(session.query(Memory)).all()}
        assert len(_audit(session, ACTION_PROMOTE_STAGED, m.id)) == 1
        kinds = [r.change_kind for r in session.query(MemoryRevision)
                 .filter(MemoryRevision.memory_id == m.id).all()]
        assert "stage_commit" in kinds
        assert client.get("/api/v1/inbox").json()["count"] == 0

    def test_keep_with_edits_records_revision(self, client, session):
        m = _memory(session)
        before = session.query(MemoryRevision).filter(MemoryRevision.memory_id == m.id).count()
        resp = client.post(
            f"/api/v1/inbox/{m.id}/keep",
            json={"title": "An edited title after human review",
                  "content": "WHY: the human tightened it. WHEN: on review.",
                  "tags": ["review", "edited"]},
            headers=AUTH,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["edited"] is True

        session.expire_all()
        row = session.get(Memory, m.id)
        assert row.title == "An edited title after human review"
        assert row.status == STATUS_ACTIVE
        assert "edited" in row.tags
        revs = (session.query(MemoryRevision)
                .filter(MemoryRevision.memory_id == m.id)
                .order_by(MemoryRevision.rev).all())
        assert len(revs) > before + 1  # an edit snapshot AND the stage_commit row
        kinds = [r.change_kind for r in revs]
        assert "edit" in kinds and "stage_commit" in kinds
        # the edit snapshot holds what the body said *before* the human touched it
        edit_rev = next(r for r in revs if r.change_kind == "edit")
        assert edit_rev.title == "A staged lesson worth reviewing"
        assert _audit(session, "edit", m.id)

    def test_keep_realm_change(self, client, session):
        m = _memory(session)
        resp = client.post(f"/api/v1/inbox/{m.id}/keep", json={"realm": "project"}, headers=AUTH)
        assert resp.status_code == 200
        session.expire_all()
        assert session.get(Memory, m.id).realm == "project"

    def test_keep_bad_realm_is_422(self, client, session):
        m = _memory(session)
        resp = client.post(f"/api/v1/inbox/{m.id}/keep", json={"realm": "secret"}, headers=AUTH)
        assert resp.status_code == 422
        session.expire_all()
        assert session.get(Memory, m.id).status == STATUS_STAGED

    def test_keep_live_row_is_409(self, client, session):
        live = _memory(session, staged=False)
        assert client.post(f"/api/v1/inbox/{live.id}/keep", headers=AUTH).status_code == 409

    def test_keep_unknown_is_404(self, client):
        assert client.post("/api/v1/inbox/deadbeef/keep", headers=AUTH).status_code == 404


# ── drop ──


class TestDrop:
    def test_drop_hard_deletes_with_tombstone(self, client, session):
        m = _memory(session)
        mid = m.id
        resp = client.post(f"/api/v1/inbox/{mid}/drop", headers=AUTH)
        assert resp.status_code == 200
        assert resp.json()["status"] == "dropped"

        session.expire_all()
        assert session.get(Memory, mid) is None
        assert session.query(MemoryRevision).filter(MemoryRevision.memory_id == mid).count() == 0
        tomb = _audit(session, ACTION_DELETE, mid)
        assert len(tomb) == 1 and tomb[0].before_hash

    def test_drop_live_row_is_409(self, client, session):
        live = _memory(session, staged=False)
        assert client.post(f"/api/v1/inbox/{live.id}/drop", headers=AUTH).status_code == 409
        session.expire_all()
        assert session.get(Memory, live.id) is not None


# ── auth ──


class TestAuth:
    WRITES = [
        ("/api/v1/inbox/abc/keep", {}),
        ("/api/v1/inbox/abc/drop", {}),
        ("/api/v1/inbox/keep-all", {}),
        ("/api/v1/inbox/drop-all", {}),
        ("/api/v1/interview/answer", {"json": {"id": "x", "answer": "y"}}),
    ]

    @pytest.mark.parametrize("path,kwargs", WRITES)
    def test_no_token_is_401(self, client, path, kwargs):
        resp = client.post(path, **kwargs)
        assert resp.status_code == 401
        assert "WWW-Authenticate" in resp.headers

    @pytest.mark.parametrize("path,kwargs", WRITES)
    def test_unconfigured_server_is_403(self, anon_client, path, kwargs):
        assert anon_client.post(path, headers=AUTH, **kwargs).status_code == 403

    def test_reads_are_open(self, anon_client):
        assert anon_client.get("/api/v1/inbox").status_code == 200
        assert anon_client.get("/api/v1/inbox/sources").status_code == 200
        assert anon_client.get("/api/v1/interview/next").status_code == 200


# ── bulk, brain-scoped ──


class TestBulk:
    def test_keep_all_is_brain_scoped(self, client, session):
        other = ensure_brain(session, "other-brain")
        session.commit()
        mine = _memory(session, title="Mine, staged in the default brain")
        theirs = _memory(session, title="Theirs, staged in another brain", brain_id=other)

        resp = client.post("/api/v1/inbox/keep-all", headers=AUTH)
        assert resp.status_code == 200
        assert resp.json()["count"] == 1
        assert resp.json()["ids"] == [mine.id]

        session.expire_all()
        assert session.get(Memory, mine.id).status == STATUS_ACTIVE
        assert session.get(Memory, theirs.id).status == STATUS_STAGED
        assert _audit(session, ACTION_PROMOTE_STAGED, mine.id)
        assert not _audit(session, ACTION_PROMOTE_STAGED, theirs.id)
        assert mine.id in {r.id for r in active_brain(active_memories(session.query(Memory))).all()}

    def test_drop_all_is_brain_scoped(self, client, session):
        other = ensure_brain(session, "other-brain")
        session.commit()
        mine = _memory(session, title="Mine, staged in the default brain")
        theirs = _memory(session, title="Theirs, staged in another brain", brain_id=other)

        resp = client.post("/api/v1/inbox/drop-all", headers=AUTH)
        assert resp.status_code == 200
        assert resp.json()["count"] == 1

        session.expire_all()
        assert session.get(Memory, mine.id) is None
        assert session.get(Memory, theirs.id) is not None
        assert _audit(session, ACTION_DELETE, mine.id)

    def test_bulk_leaves_hidden_personal_alone(self, client, session):
        personal = _memory(session, title="A personal staged note about home", realm="personal")
        _memory(session, title="A professional staged lesson")
        assert client.post("/api/v1/inbox/keep-all", headers=AUTH).json()["count"] == 1
        session.expire_all()
        assert session.get(Memory, personal.id).status == STATUS_STAGED

        resp = client.post("/api/v1/inbox/keep-all", params={"include_personal": "true"}, headers=AUTH)
        assert resp.json()["count"] == 1
        session.expire_all()
        assert session.get(Memory, personal.id).status == STATUS_ACTIVE

    def test_bulk_on_empty_pen(self, client):
        assert client.post("/api/v1/inbox/keep-all", headers=AUTH).json()["count"] == 0
        assert client.post("/api/v1/inbox/drop-all", headers=AUTH).json()["count"] == 0


# ── sources ──


class TestSources:
    def test_degrades_to_not_configured(self, client, session):
        _memory(session, agent="sync:claude-ai")
        _memory(session, title="Imported from a Claude export file", agent="import:claude")
        data = client.get("/api/v1/inbox/sources").json()
        by_name = {s["name"]: s for s in data["sources"]}
        assert list(by_name) == ["claude-ai", "claude-code", "claude-export"]
        for s in by_name.values():
            assert set(s) == {"name", "configured", "last_run", "last_error", "staged"}

        assert by_name["claude-ai"]["configured"] is False
        assert by_name["claude-ai"]["last_run"] is None
        assert by_name["claude-ai"]["staged"] == 1
        # an import that has written rows counts as configured; its last run is the newest row
        assert by_name["claude-export"]["configured"] is True
        assert by_name["claude-export"]["last_run"]
        assert by_name["claude-export"]["staged"] == 1
        assert by_name["claude-code"]["staged"] == 0

    def test_reads_claude_ai_cursor_next_to_db(self, client, monkeypatch, tmp_path):
        db = tmp_path / "somewhere" / "memee.db"
        db.parent.mkdir(parents=True)
        monkeypatch.setenv("MEMEE_DB_PATH", str(db))
        (db.parent / "sync-claude-ai.json").write_text(json.dumps({
            "last_run": "2026-09-02T06:00:00+00:00",
            "last_error": None,
            "cursor": {"after": "abc"},
        }))
        s = {s["name"]: s for s in client.get("/api/v1/inbox/sources").json()["sources"]}["claude-ai"]
        assert s["configured"] is True
        assert s["last_run"] == "2026-09-02T06:00:00+00:00"
        assert s["last_error"] is None

    def test_unreadable_cursor_reports_error(self, client, monkeypatch, tmp_path):
        db = tmp_path / "memee.db"
        monkeypatch.setenv("MEMEE_DB_PATH", str(db))
        (tmp_path / "sync-claude-ai.json").write_text("{not json")
        s = {s["name"]: s for s in client.get("/api/v1/inbox/sources").json()["sources"]}["claude-ai"]
        assert s["configured"] is True
        assert "unreadable" in (s["last_error"] or "")


# ── today's question ──


def _contradiction(session):
    a = Memory(type=MemoryType.PATTERN.value, title="Always use a timeout",
               content="set timeouts on every outbound call", tags=["net"],
               has_conflict=True, maturity=MaturityLevel.CANON.value,
               confidence_score=0.9)
    b = Memory(type=MemoryType.ANTI_PATTERN.value, title="Never use a timeout here",
               content="the batch job must not time out", tags=["net"],
               maturity=MaturityLevel.CANON.value, confidence_score=0.8)
    session.add_all([a, b])
    session.flush()
    session.add(MemoryConnection(source_id=a.id, target_id=b.id,
                                 relationship_type="contradicts", strength=0.9))
    session.commit()
    return a, b


class TestInterview:
    def test_empty_brain_has_no_question(self, client):
        assert client.get("/api/v1/interview/next").json() == {"question": None}

    def test_contradiction_becomes_the_question(self, client, session):
        a, b = _contradiction(session)
        q = client.get("/api/v1/interview/next").json()["question"]
        assert q is not None
        assert set(q) == {"id", "key", "kind", "text", "hint", "memory", "options"}
        assert q["kind"] == "contradiction"
        assert q["id"] == q["key"]
        assert a.title in q["text"] and b.title in q["text"]
        # The engine orders the two sides by memory id (stable key); the
        # question text, the options and ``memory`` all follow that order.
        first, second = (a, b) if q["memory"]["id"] == a.id else (b, a)
        assert q["options"] == [first.title, second.title]
        assert q["memory"] == {"id": first.id, "title": first.title}
        assert q["text"].index(first.title) < q["text"].index(second.title)
        # asking again re-shows the same open question, no second slot spent
        assert client.get("/api/v1/interview/next").json()["question"]["id"] == q["id"]

    def test_answer_settles_and_closes(self, client, session):
        a, b = _contradiction(session)
        q = client.get("/api/v1/interview/next").json()["question"]
        resp = client.post("/api/v1/interview/answer",
                           json={"id": q["id"], "answer": a.title}, headers=AUTH)
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "settled"
        # answered → nothing more today
        assert client.get("/api/v1/interview/next").json()["question"] is None

    def test_still_true_gets_yes_no_options(self, client, session):
        old = datetime.now(timezone.utc) - timedelta(days=200)
        session.add(Memory(type=MemoryType.PATTERN.value,
                           title="Postgres connections are pooled per worker",
                           content="one pool per worker process, never per request",
                           tags=["db"], confidence_score=0.92,
                           maturity=MaturityLevel.CANON.value, created_at=old))
        session.commit()
        q = client.get("/api/v1/interview/next").json()["question"]
        assert q["kind"] == "still_true"
        assert q["options"] == ["Still true", "No longer"]
        resp = client.post("/api/v1/interview/answer",
                           json={"id": q["id"], "answer": "Still true"}, headers=AUTH)
        assert resp.json()["status"] == "confirmed"

    def test_snooze_and_skip(self, client, session):
        _contradiction(session)
        q = client.get("/api/v1/interview/next").json()["question"]
        resp = client.post("/api/v1/interview/answer",
                           json={"id": q["id"], "action": "snooze"}, headers=AUTH)
        assert resp.json()["status"] == "snoozed"
        assert resp.json()["until"]
        assert client.get("/api/v1/interview/next").json()["question"] is None

    def test_unknown_question_is_404(self, client):
        resp = client.post("/api/v1/interview/answer",
                           json={"id": "nope", "answer": "x"}, headers=AUTH)
        assert resp.status_code == 404
