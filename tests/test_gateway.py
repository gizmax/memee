"""memee gateway, the shared-server relay, and Codex transcripts."""

from __future__ import annotations

import io
import json
import os
import threading
import time

import httpx
import pytest
from starlette.testclient import TestClient

from memee import gateway as gw

KEY = {"authorization": "Bearer k"}


class FakeRecall:
    def __init__(self, notes="- [mem:abc] Deploy on Fridays is banned", fail=False):
        self.note, self.fail, self.calls = notes, fail, []

    def persona(self, project):
        if self.fail:
            raise RuntimeError("db locked")
        return f"# Working with X ({project})"

    def notes(self, question, project, sid, agent):
        self.calls.append((question, project, sid, agent))
        if self.fail:
            raise RuntimeError("db locked")
        return self.note


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMEE_HOME", str(tmp_path))
    return tmp_path


def _client(recall, seen):
    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            ids = ["shared", "only-a"] if request.url.host == "a" else ["shared"]
            return httpx.Response(200, json={"data": [{"id": i} for i in ids]})
        body = json.loads(request.content)
        seen.append((request.url.host, request.headers.get("authorization"), body))
        if body.get("stream"):
            chunks = [{"choices": [{"delta": {"content": c}}]} for c in ("Ne", " v pátek")]
            sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ne."}}]})

    ups = [gw.Upstream("a", "http://a/v1", "secret-a"), gw.Upstream("b", "http://b/v1")]
    return TestClient(gw.build_app(ups, "k", recall=recall,
                                   transport=httpx.MockTransport(upstream)))


def _ask(client, path="/v1/chat/completions", headers=KEY, **kw):
    body = {"model": "only-a", "messages": [{"role": "user", "content": "Can I deploy?"}], **kw}
    return client.post(path, json=body, headers=headers)


def test_memory_is_added_and_the_conversation_kept_without_it(home):
    seen, recall = [], FakeRecall()
    with _client(recall, seen) as c:
        r = _ask(c, "/p/Orbita/v1/chat/completions", stream=True)
    assert "v p" in r.text and r.status_code == 200
    host, auth, body = seen[0]
    assert (host, auth) == ("a", "Bearer secret-a")
    assert body["messages"][0] == {"role": "system", "content": "# Working with X (Orbita)"}
    assert body["messages"][1]["content"].startswith("Can I deploy?")
    assert "Fridays" in body["messages"][1]["content"]
    assert recall.calls[0][1] == "Orbita"
    (log,) = gw.log_dir().glob("*.jsonl")
    assert log.stat().st_mode & 0o077 == 0
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert [r["message"]["content"] for r in rows] == ["Can I deploy?", "Ne v pátek"]


def test_key_is_required_and_paths_are_limited(home):
    seen = []
    with _client(FakeRecall(), seen) as c:
        assert _ask(c, headers={}).status_code == 401
        assert _ask(c, headers={"authorization": "Bearer é".encode("latin-1")}).status_code == 401
        assert c.post("/v1/mcp/execute", json={}, headers=KEY).status_code == 404
        assert c.get("/").status_code == 200
    assert seen == []


def test_a_broken_memory_never_breaks_the_chat(home):
    seen = []
    with _client(FakeRecall(fail=True), seen) as c:
        assert _ask(c).json()["choices"][0]["message"]["content"] == "Ne."
    assert seen[0][2]["messages"] == [{"role": "user", "content": "Can I deploy?"}]


def test_a_slow_start_does_not_hold_the_chat(home, monkeypatch):
    release = threading.Event()
    recall = FakeRecall()
    recall.warm = lambda: release.wait(20)
    monkeypatch.setattr(gw, "WARM_UP_WAIT", 0.05)
    seen = []
    with _client(recall, seen) as c:
        assert _ask(c).status_code == 200
        assert recall.calls == []  # the model is still loading
        release.set()
        time.sleep(0.2)
        _ask(c)
    assert "Fridays" in seen[1][2]["messages"][1]["content"]


ASK_TRIAL = [{"role": "user", "content": "How long is the Orbita trial period?"}]


def test_a_stuck_lookup_falls_back_to_words_and_the_last_persona(home, monkeypatch):
    monkeypatch.setenv("MEMEE_GATEWAY_MEMORY_TIMEOUT", "0.4")
    monkeypatch.setattr(gw, "HEDGE_AFTER", 0.05)
    release, seen, recall = threading.Event(), [], FakeRecall()
    recall.notes = lambda *a: release.wait(5) and "too late"
    recall.persona = lambda *a: release.wait(5) and "too late"
    recall.last_persona = lambda project: "# Working with X (from before)"
    recall.quick_notes = lambda q, project: "- [mem:abc] Trial is 7 days"
    with _client(recall, seen) as c:
        started = time.monotonic()
        assert _ask(c, messages=ASK_TRIAL).status_code == 200
        took = time.monotonic() - started
        release.set()
    system, user = (m["content"] for m in seen[0][2]["messages"])
    assert "from before" in system and "7 days" in user and took < 3


@pytest.mark.parametrize("notes, fail, says", [
    ("", False, "has no note on this"), ("", True, "did not answer in time"),
])
def test_the_model_is_told_when_there_is_nothing_to_go_by(home, notes, fail, says):
    seen = []
    with _client(FakeRecall(notes, fail), seen) as c:
        _ask(c, messages=ASK_TRIAL)
        _ask(c, messages=[{"role": "user", "content": "ok"}])
    assert says in seen[0][2]["messages"][-1]["content"]
    assert seen[1][2]["messages"][-1]["content"] == "ok"


def test_word_search_needs_no_model_and_knows_the_gloss(home, session, org, monkeypatch):
    from memee.storage.models import Memory

    def boom(*a, **k):
        raise AssertionError("model used")

    monkeypatch.setattr("memee.engine.router._prompt_vector", boom)
    session.add_all([
        Memory(type="decision", title="Zkušební doba je sedm dní", tags=["x"],
               content="Dva dny byly málo", summary="Orbita trial period is seven days"),
        Memory(type="decision", title="Barva ikony", content="Modrá, protože se líbí",
               tags=["x"], summary="Icon colour is blue"),
    ])
    session.commit()
    recall = gw.Recall()
    recall._engine = session.get_bind()
    text = recall.quick_notes("How long is the Orbita trial?", "")
    assert "sedm dní" in text and "ikony" not in text
    assert recall.last_persona("") == ""


def test_off_switch_and_plain_routes_are_untouched(home):
    seen = []
    with _client(FakeRecall(), seen) as c:
        _ask(c, headers={**KEY, "x-memee": "off"})
        _ask(c, "/v1/messages")
    assert all(len(b["messages"]) == 1 for _, _, b in seen)
    assert not gw.log_dir().exists()


@pytest.mark.parametrize("system,helper", [
    ("You name chat conversations. Reply with ONLY a title of 3 to 6 words.", True),
    ("You suggest follow-up questions for a conversation.", True),
    ("You distill a chat session into a structured digest.", True),
    ("You are a conversation compaction engine. You produce a summary of the chat.", True),
    ("You are a careful lawyer. Answer briefly.", False),
    ("You are an agent. " + "Rules. " * 600 + "You may name chat conversations.", False),
])
def test_a_clients_own_helper_calls_get_no_memory(home, system, helper):
    seen, recall = [], FakeRecall()
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": "Can I deploy?"}]
    with _client(recall, seen) as c:
        _ask(c, messages=msgs)
        _ask(c, messages=[*msgs, {"role": "assistant", "content": "x"},
                          {"role": "user", "content": "And now?"}])
    assert (seen[0][2]["messages"] == msgs) is helper
    assert seen[1][2]["messages"] != msgs and len(recall.calls) == (1 if helper else 2)


def test_models_from_several_servers_do_not_shadow_each_other(home):
    seen = []
    with _client(FakeRecall(), seen) as c:
        ids = [m["id"] for m in c.get("/v1/models", headers=KEY).json()["data"]]
        assert ids == ["shared", "only-a", "b/shared"]
        _ask(c, model="b/shared")
    assert seen[0][0] == "b" and seen[0][2]["model"] == "shared"
    assert seen[0][1] is None


def test_enrich_keeps_the_prefix_and_the_input():
    msgs = [
        {"role": "system", "content": "You are terse."},
        {"role": "user", "content": [{"type": "text", "text": "What is this?"}]},
        {"role": "assistant", "content": None, "tool_calls": []},
        {"role": "tool", "content": "42"},
    ]
    before = json.dumps(msgs)
    once = gw.enrich(msgs, "PERSONA", "NOTE")
    assert json.dumps(msgs) == before
    assert once[0]["content"] == "You are terse.\n\nPERSONA"
    assert once[1]["content"][0]["text"] == "What is this?"
    assert "NOTE" in once[1]["content"][1]["text"] and once[2:] == msgs[2:]
    assert gw.enrich(once, "", "NOTE") == once


def test_key_of_a_local_server_is_not_sent_elsewhere(home, monkeypatch):
    from memee.config import settings

    monkeypatch.setattr(settings, "llm_api_key", "local-key")
    ups = gw.load_upstreams(["m5=http://127.0.0.1:8000", "gx=http://10.0.0.5:18000/v1"])
    assert [(u.base_url, u.api_key) for u in ups] == [
        ("http://127.0.0.1:8000/v1", "local-key"), ("http://10.0.0.5:18000/v1", ""),
    ]
    assert "local-key" not in repr(ups)
    assert gw.ensure_token() == gw.ensure_token()


def test_recall_finds_live_notes_only(home, session, org, monkeypatch):
    from memee.storage.models import Memory

    vec = [1.0, 0.0]
    monkeypatch.setattr("memee.engine.router._prompt_vector", lambda *_: vec)
    for title, emb, maturity in (
        ("Deploy window is Tuesday morning", [1.0, 0.0], "hypothesis"),
        ("Deploy window was Friday evening", [1.0, 0.0], "deprecated"),
        ("Deploy window of an unrelated topic", [0.0, 1.0], "hypothesis"),
    ):
        session.add(Memory(type="decision", title=title, content=f"{title} because of ops",
                           maturity=maturity, embedding=emb, tags=["deploy"]))
    session.commit()
    recall = gw.Recall()
    recall._engine = session.get_bind()
    text = recall.notes("When is the deploy window?", "", "s1", "gateway:test")
    assert "Tuesday" in text and "Friday" not in text and "unrelated" not in text
    assert recall.notes("ok", "", "s1", "gateway:test") == ""


def test_the_closest_meaning_is_not_outvoted_by_common_words(home, session, org, monkeypatch):
    from memee.storage.models import Memory

    monkeypatch.setattr("memee.engine.router._prompt_vector", lambda *_: [1.0, 0.0])
    notes = [Memory(type="decision", title=f"Deploy window note {i}", content="deploy window talk",
                    embedding=[0.6, 0.8], tags=["x"]) for i in range(8)]
    right = Memory(type="decision", title="Tuesdays only", content="Releases happen then",
                   embedding=[1.0, 0.0], tags=["x"])
    session.add_all([*notes, right])
    session.commit()
    monkeypatch.setattr("memee.engine.search.search_memories", lambda *a, **k: [
        {"memory": m} for m in [*notes, right]])
    recall = gw.Recall()
    recall._engine = session.get_bind()
    assert "Tuesdays only" in recall.notes("When is the deploy window?", "", "s1", "gateway:t")


def test_a_note_written_without_a_vector_is_indexed(home, session, org, monkeypatch):
    from memee.storage.models import Memory

    monkeypatch.setattr("memee.engine.embeddings.embed_memory_text", lambda *a, **k: [1.0, 0.0])
    monkeypatch.setattr("memee.engine.router._prompt_vector", lambda *_: [1.0, 0.0])
    session.add(Memory(type="decision", title="Main memory stays on the laptop",
                       content="Because moving it would create two brains", tags=["ops"]))
    session.commit()
    recall = gw.Recall()
    recall._engine = session.get_bind()
    ask = ("Where does the main memory stay?", "", "s1", "gateway:t")
    assert recall.notes(*ask) == ""
    assert recall.index_new() == 1
    assert "laptop" in recall.notes(*ask)


# ── Codex ──


def _codex(path, source="vscode", thread="user"):
    def msg(role, text, **kw):
        kind = "input_text" if role == "user" else "output_text"
        return {"type": "response_item", "payload": {
            "type": "message", "role": role, "content": [{"type": kind, "text": text}], **kw}}

    rows = [
        {"type": "session_meta", "payload": {
            "id": "cx-1", "cwd": "/work/x", "source": source, "thread_source": thread}},
        msg("developer", "rules"), msg("user", "# AGENTS.md instructions\n…"),
        msg("user", "Rename the map layer"),
        msg("assistant", "Looking…", phase="commentary"),
        {"type": "event_msg", "payload": {"type": "token_count"}},
        msg("assistant", "Renamed.", phase="final_answer"),
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_codex_sessions_are_read_like_any_other(tmp_path, monkeypatch):
    from memee.engine import transcript as t

    day = tmp_path / "sessions" / "2026" / "12" / "20"
    mine = _codex(day / "rollout-a.jsonl")
    _codex(day / "rollout-b.jsonl", source="exec")
    _codex(day / "rollout-c.jsonl", source={"subagent": {}}, thread="subagent")
    old = _codex(day / "rollout-d.jsonl")
    os.utime(old, (time.time() - 30 * 86400,) * 2)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    assert [p for _, p in t.codex_transcripts()] == [mine]
    assert [(x.role, x.text) for x in t.parse_transcript(mine)] == [
        ("user", "Rename the map layer"), ("assistant", "Renamed."),
    ]
    assert t.transcript_session_id(mine) == "cx-1" and t.transcript_cwd(mine) == "/work/x"


def test_codex_citations_count_for_codex_wherever_they_were_said(
    tmp_path, session, org, monkeypatch,
):
    from datetime import datetime, timedelta, timezone

    from memee.engine import transcript as t
    from memee.storage.models import AuditEvent, Memory

    now = datetime.now(timezone.utc)
    old = Memory(type="decision", title="Trial is seven days", content="because of review",
                 tags=["x"], created_at=now - timedelta(days=3))
    fresh = Memory(type="decision", title="Icon is blue now", content="because it is nice",
                   tags=["x"], created_at=now - timedelta(minutes=2))
    session.add_all([old, fresh])
    session.commit()
    path = _codex(tmp_path / "rollout-long.jsonl")
    rows = path.read_text().splitlines()
    said = {"timestamp": now.isoformat(), "type": "response_item", "payload": {
        "type": "message", "role": "assistant", "phase": "commentary",
        "content": [{"type": "output_text", "text":
                     f"Using [mem:{old.id[:8]}], saved [mem:{fresh.id[:8]}]"}]}}
    noise = {"type": "response_item", "payload": {
        "type": "custom_tool_call_output", "output": "z" * 5000}}
    rows[2:2] = [json.dumps(said)] + [json.dumps(noise)] * 5
    path.write_text("\n".join(rows))
    monkeypatch.setenv("MEMEE_MAX_TRANSCRIPT_BYTES", "4000")  # a byte tail would miss it

    assert [x.text for x in t.parse_transcript(path)] == ["Rename the map layer", "Renamed."]
    assert t.learn_from_transcript(session, path, agent="session-learn")["cited"] == 1
    (row,) = session.query(AuditEvent).filter_by(action="validate_cited").all()
    assert (row.memory_id, row.actor_agent) == (old.id, "codex-mcp-client")


def test_a_choice_made_mid_conversation_reaches_the_learning_model(home):
    from memee.engine.session_llm import CONDENSE_MAX_CHARS, condense_transcript

    msgs = []
    for i in range(60):
        msgs += [{"role": "user", "content": f"Question {i} " + "x" * 400},
                 {"role": "assistant", "content": f"Answer {i} " + "y" * 900}]
    few = [{"role": "user", "content": "Which database?"},
           {"role": "assistant", "content": "SQLite, because it is one user."},
           {"role": "user", "content": "And the icon?"}]
    path = gw.save_conversation("s1", few, "Blue.", project="", client="gateway:t", model="m")
    assert "SQLite, because" in condense_transcript(path)[0]
    path = gw.save_conversation("s2", msgs[:-1], "End.", project="", client="gateway:t", model="m")
    text, turns = condense_transcript(path)
    assert turns == 120 and len(text) <= CONDENSE_MAX_CHARS
    assert "Question 0 " in text and "Question 59 " in text and "Question 3" in text


# ── Shared server ──


def test_stdio_client_is_relayed_and_survives_a_restart(home, monkeypatch):
    import socket

    import uvicorn
    from mcp.server.fastmcp import FastMCP

    from memee import hook_endpoint, mcp_bridge, provenance, serve_http

    def start(port):
        server = FastMCP("t")

        @server.tool()
        def whoami() -> str:
            return "|".join((provenance.bridge_header(server, "x-memee-agent"),
                             provenance.mcp_client_info(server)[0]))

        app = serve_http.build_http_app(server, token="other",
                                        hook_token=hook_endpoint.ensure_token())
        u = uvicorn.Server(uvicorn.Config(app, port=port, log_level="error"))
        thread = threading.Thread(target=u.run, daemon=True)
        thread.start()
        while not u.started:
            time.sleep(0.02)
        hook_endpoint.write_state("127.0.0.1", port)
        return u, thread

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(mcp_bridge.hook_client, "client_db_identity",
                        hook_endpoint.server_db_identity)
    monkeypatch.setenv("MEMEE_AGENT", "fleet-é")
    assert not mcp_bridge.server_supports_bridge()
    server, thread = start(port)
    assert mcp_bridge.server_supports_bridge()

    r, w = os.pipe()
    out = io.BytesIO()
    bridge = mcp_bridge.Bridge(stdin=os.fdopen(r, "rb"), stdout=out)
    runner = threading.Thread(target=bridge.run, daemon=True)
    runner.start()
    pipe = os.fdopen(w, "wb", buffering=0)

    def rpc(id_, method, params):
        pipe.write(json.dumps({"jsonrpc": "2.0", "id": id_, "method": method,
                               "params": params}).encode() + b"\n")
        deadline = time.time() + 20
        while time.time() < deadline:
            for line in out.getvalue().splitlines():
                msg = json.loads(line)
                if msg.get("id") == id_ and "method" not in msg:
                    return msg
            time.sleep(0.02)
        raise AssertionError(f"no reply to {method}: {out.getvalue()!r}")

    info = {"protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "codex", "version": "1"}}
    assert "result" in rpc(1, "initialize", info)
    pipe.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
    call = {"name": "whoami", "arguments": {}}
    assert rpc(2, "tools/call", call)["result"]["content"][0]["text"] == "fleet-é|codex"

    server.should_exit = server.force_exit = True
    thread.join(10)
    server, thread = start(port)
    assert rpc(3, "tools/call", call)["result"]["content"][0]["text"] == "fleet-é|codex"
    pipe.close()
    runner.join(10)
    assert not runner.is_alive()
    server.should_exit = server.force_exit = True


def test_local_mcp_route_refuses_everyone_without_the_token():
    from memee.hook_endpoint import check_request

    def scope(peer="127.0.0.1", method="GET", **headers):
        h = {"host": "127.0.0.1:7877", **headers}
        return {"type": "http", "client": (peer, 1), "method": method,
                "headers": [(k.replace("_", "-").encode(), v.encode()) for k, v in h.items()]}

    ok = {"x_memee_hook_token": "t"}
    allow = ("GET", "POST")
    assert check_request(scope(**ok), "t", methods=allow) is None
    assert check_request(scope(), "t", methods=allow)[0] == 401
    assert check_request(scope("100.1.2.3", **ok), "t", methods=allow)[0] == 404
    assert check_request(scope(origin="http://x", **ok), "t", methods=allow)[0] == 403
    assert check_request(scope(tailscale_funnel_request="1", **ok), "t", methods=allow)[0] == 404
