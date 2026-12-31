"""v2.4.21 (plan 2.5) — MCP resources and prompts.

Tools only fire when the model decides to call them. A client that speaks
the whole protocol — Osaurus, ChatGPT's developer-mode connector, any host
with a resource picker — can attach organizational context directly, with
no tool-call luck involved. Three resources and two prompts do that.

The registrations are plain FastMCP decorators, so they are served by
whichever transport is running. These tests exercise them twice: through
the server object (content assertions) and through a real in-memory MCP
``ClientSession`` (wire assertions), which is the same session type the
stdio and streamable-HTTP transports drive.
"""

from __future__ import annotations

import asyncio
from urllib.parse import quote

import pytest

import memee.mcp_server as ms
from memee.storage.models import MaturityLevel, Memory, MemoryType


CANON_TITLE = "Connection pools must be sized to the worker count"
CONTEXT_TITLE = "Half-migrated the uploader to the async client"


@pytest.fixture
def wired(session, monkeypatch):
    """Point the MCP server's session factory at the test DB."""
    monkeypatch.setattr(ms, "_get_session", lambda: session)
    return session


@pytest.fixture
def seeded(wired):
    """One canon memory and one open context blob."""
    from memee.engine.context_store import write_context

    memory = Memory(
        type=MemoryType.PATTERN.value,
        title=CANON_TITLE,
        content="A pool smaller than the worker count serialises the "
                "workers behind each other; larger wastes connections.",
        tags=["database", "pooling"],
        maturity=MaturityLevel.CANON.value,
        confidence_score=0.91,
        validation_count=12,
        project_count=6,
    )
    wired.add(memory)
    wired.commit()

    write_context(
        wired,
        CONTEXT_TITLE,
        "httpx client is wired in uploader.py; the retry decorator still "
        "assumes the sync signature. Next: port the decorator.",
        project="/tmp/demo-project",
        agent="claude-code",
        session_id="sess-resources",
    )
    return wired


def _read(uri: str) -> str:
    chunks = asyncio.run(ms.mcp.read_resource(uri))
    return "\n".join(str(c.content) for c in chunks)


# ── Registration ────────────────────────────────────────────────────────


def test_static_resources_are_registered():
    uris = {str(r.uri) for r in asyncio.run(ms.mcp.list_resources())}
    assert {"memee://canon", "memee://contexts", "memee://persona"} <= uris


def test_the_project_brief_is_registered_as_a_template():
    templates = {
        t.uriTemplate for t in asyncio.run(ms.mcp.list_resource_templates())
    }
    assert "memee://project/{path}/brief" in templates


def test_all_prompts_are_listed_with_descriptions():
    prompts = {p.name: p for p in asyncio.run(ms.mcp.list_prompts())}
    assert set(prompts) == {"brief", "record_learnings", "persona"}
    assert all((p.description or "").strip() for p in prompts.values())
    # ``brief`` takes the task; the other two take nothing.
    brief_args = {a.name for a in (prompts["brief"].arguments or [])}
    assert "task" in brief_args
    assert not (prompts["record_learnings"].arguments or [])
    assert not (prompts["persona"].arguments or [])


def test_resources_are_not_gated_behind_the_admin_split(monkeypatch):
    """The admin env var hides tools, never resources or prompts."""
    import importlib

    monkeypatch.delenv(ms.ADMIN_ENV, raising=False)
    module = importlib.reload(ms)
    try:
        uris = {str(r.uri) for r in asyncio.run(module.mcp.list_resources())}
        assert "memee://canon" in uris
        names = {p.name for p in asyncio.run(module.mcp.list_prompts())}
        assert names == {"brief", "record_learnings", "persona"}
    finally:
        importlib.reload(ms)


# ── Content ─────────────────────────────────────────────────────────────


def test_canon_resource_renders_canon_memories(seeded):
    body = _read("memee://canon")
    assert "# Memee canon" in body
    assert CANON_TITLE in body
    assert "maturity: canon" in body
    assert "1 memories at CANON maturity" in body


# ── memee://persona — the universal delivery path ───────────────────────
#
# A client with an instruction file gets the persona written into it by
# ``memee doctor``. A client that only speaks MCP — a local model in Osaurus,
# an oMLX/Ollama front-end, a phone connector — reads it here instead, with no
# file to install and nothing to paste.


def _seed_persona(session):
    from memee.engine.profile import set_fact

    set_fact(session, "name", "Tom Hartmann", pinned=True)
    session.add(Memory(
        type=MemoryType.ANTI_PATTERN.value,
        title="Never ship without a timeout on outbound HTTP",
        content="A hung upstream pins a worker forever; always set one.",
        tags=["http"],
        maturity=MaturityLevel.CANON.value,
        confidence_score=0.93,
        validation_count=14,
        project_count=7,
        realm="professional",
    ))
    session.add(Memory(
        type=MemoryType.PATTERN.value,
        title="A private note about my family recipe",
        content="Grandmother's dumplings, do not share.",
        tags=["home"],
        maturity=MaturityLevel.CANON.value,
        confidence_score=0.95,
        validation_count=14,
        project_count=7,
        realm="personal",
    ))
    session.commit()


def test_persona_resource_primes_with_identity_and_principles(wired):
    _seed_persona(wired)
    body = _read("memee://persona")
    assert "Working with Tom Hartmann" in body
    assert "## Who they are" in body
    assert "timeout" in body


def test_persona_resource_withholds_the_personal_realm(wired):
    """A resource is read by whoever asked; personal stays out by default."""
    _seed_persona(wired)
    body = _read("memee://persona")
    assert "dumplings" not in body


def test_persona_prompt_frames_the_document_as_standing_context(wired):
    _seed_persona(wired)
    text = ms.persona()
    assert "Working with Tom Hartmann" in text
    assert "before answering" in text.lower()
    assert "dumplings" not in text


def test_canon_resource_says_so_when_there_is_no_canon(wired):
    body = _read("memee://canon")
    assert "0 memories at CANON maturity" in body
    assert "Nothing has reached canon yet" in body


def test_canon_resource_excludes_lower_maturity(wired):
    wired.add(Memory(
        type=MemoryType.PATTERN.value,
        title="An unproven hunch about caching",
        content="Might be worth caching the tag index.",
        tags=["cache"],
        maturity=MaturityLevel.HYPOTHESIS.value,
    ))
    wired.commit()
    body = _read("memee://canon")
    assert "unproven hunch" not in body


def test_canon_resource_withholds_personal_and_confidential(wired):
    """The always-served canon resource must apply the same realm/sensitivity
    filter its sibling canon_list tool does — no personal/confidential canon
    leak (loop iter 5, agents N+O)."""
    def _canon(title, content, **kw):
        return Memory(
            type=MemoryType.PATTERN.value, title=title, content=content,
            tags=["x"], maturity=MaturityLevel.CANON.value,
            confidence_score=0.9, validation_count=12, project_count=6, **kw,
        )

    wired.add_all([
        _canon("Shareable pro canon rule for the team", "always set a timeout",
               realm="professional", sensitivity="internal"),
        _canon("Private canon about the owner's home", "a personal home detail",
               realm="personal", sensitivity="internal"),
        _canon("Confidential canon with a contact", "reach owner@example.com",
               realm="professional", sensitivity="confidential"),
    ])
    wired.commit()

    body = _read("memee://canon")
    assert "Shareable pro canon rule" in body
    assert "Private canon about the owner" not in body, "personal canon leaked"
    assert "Confidential canon" not in body, "confidential canon leaked"


def test_contexts_resource_returns_bodies_not_pointers(seeded, monkeypatch):
    # The resource scopes to the serving process's project (cwd) plus global
    # blobs (plan #8), so point cwd at the seeded blob's project.
    monkeypatch.setattr("os.getcwd", lambda: "/tmp/demo-project")
    body = _read("memee://contexts")
    assert CONTEXT_TITLE in body
    assert "port the decorator" in body
    assert "1 unfinished handoff" in body
    assert "handle: `[ctx:" in body


def test_contexts_resource_scoped_to_project(seeded, monkeypatch):
    # From an unrelated project the blob filed under /tmp/demo-project must
    # NOT leak into the resource (plan #8 — cross-project handoff isolation).
    monkeypatch.setattr("os.getcwd", lambda: "/tmp/some-other-project")
    body = _read("memee://contexts")
    assert CONTEXT_TITLE not in body
    assert "0 unfinished handoff" in body


def test_contexts_resource_empty_state(wired):
    body = _read("memee://contexts")
    assert "Nothing is parked" in body


def test_project_brief_resource_decodes_a_uri_encoded_path(seeded, tmp_path):
    uri = f"memee://project/{quote(str(tmp_path), safe='')}/brief"
    body = _read(uri)
    assert body.startswith("# Briefing - ")
    assert str(tmp_path) in body
    # It is the router's real output, budget footer and all.
    assert "budget]" in body


def test_project_brief_resource_tolerates_an_unregistered_path(wired):
    body = _read(f"memee://project/{quote('/no/such/project', safe='')}/brief")
    assert "# Briefing" in body


def test_resource_bodies_are_capped(monkeypatch, wired):
    monkeypatch.setattr(ms, "MAX_RESOURCE_CHARS", 200)
    for i in range(20):
        wired.add(Memory(
            type=MemoryType.PATTERN.value,
            title=f"Canon memory number {i} about connection handling",
            content="x" * 400,
            tags=["database"],
            maturity=MaturityLevel.CANON.value,
            confidence_score=0.9,
        ))
    wired.commit()
    body = _read("memee://canon")
    assert "Truncated at" in body
    assert len(body) < 1000


# ── Prompts ─────────────────────────────────────────────────────────────


def test_brief_prompt_renders_the_router_output(seeded, tmp_path):
    result = asyncio.run(ms.mcp.get_prompt("brief", {"task": "tune the pool"}))
    text = result.messages[0].content.text
    assert "routed to this task: tune the pool" in text
    assert "budget]" in text


def test_brief_prompt_without_a_task_still_renders(seeded):
    result = asyncio.run(ms.mcp.get_prompt("brief", {}))
    text = result.messages[0].content.text
    assert "Organizational knowledge for this project" in text


def test_record_learnings_prompt_names_all_three_write_paths():
    result = asyncio.run(ms.mcp.get_prompt("record_learnings", {}))
    text = result.messages[0].content.text
    assert "memory_record" in text
    assert "antipattern_record" in text
    assert "context_write" in text
    # And is explicit that recording nothing is a valid outcome.
    assert "record nothing" in text.lower()


# ── Wire level: a real MCP client session ───────────────────────────────


def _round_trip(coro_factory):
    """Drive the FastMCP server through an in-memory ClientSession."""
    from mcp.shared.memory import create_connected_server_and_client_session

    async def run():
        async with create_connected_server_and_client_session(ms.mcp) as client:
            return await coro_factory(client)

    return asyncio.run(run())


def test_client_session_lists_and_reads_every_resource(seeded, tmp_path, monkeypatch):
    # memee://contexts scopes to cwd (plan #8); point it at the seeded blob's
    # project so the round-trip sees the handoff body.
    monkeypatch.setattr("os.getcwd", lambda: "/tmp/demo-project")

    async def scenario(client):
        listed = await client.list_resources()
        canon = await client.read_resource("memee://canon")
        contexts = await client.read_resource("memee://contexts")
        brief = await client.read_resource(
            f"memee://project/{quote(str(tmp_path), safe='')}/brief"
        )
        return listed, canon, contexts, brief

    listed, canon, contexts, brief = _round_trip(scenario)

    assert {str(r.uri) for r in listed.resources} >= {
        "memee://canon", "memee://contexts",
    }
    assert CANON_TITLE in canon.contents[0].text
    assert CONTEXT_TITLE in contexts.contents[0].text
    assert "# Briefing" in brief.contents[0].text


def test_client_session_lists_and_gets_prompts(seeded):
    async def scenario(client):
        listed = await client.list_prompts()
        rendered = await client.get_prompt("brief", {"task": "tune the pool"})
        checklist = await client.get_prompt("record_learnings", {})
        return listed, rendered, checklist

    listed, rendered, checklist = _round_trip(scenario)

    assert {p.name for p in listed.prompts} == {
        "brief", "record_learnings", "persona",
    }
    assert "tune the pool" in rendered.messages[0].content.text
    assert "context_write" in checklist.messages[0].content.text


# ── Streamable-HTTP: the same registrations, the other transport ────────


def _sse_payloads(text: str) -> list[dict]:
    """Extract JSON bodies from a text/event-stream response."""
    import json as _json

    out = []
    for line in text.splitlines():
        if line.startswith("data: "):
            try:
                out.append(_json.loads(line[len("data: "):]))
            except ValueError:
                continue
    return out


def test_streamable_http_serves_the_same_resources_and_prompts(seeded):
    """No transport-specific code: the HTTP app lists what stdio lists."""
    from starlette.testclient import TestClient

    from memee import serve_http as sh

    app = sh.build_http_app(allowed_hosts=["testserver"])
    headers = {"Accept": "application/json, text/event-stream"}

    with TestClient(app) as client:
        init = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "pytest-client", "version": "1.0"},
            },
        })
        assert init.status_code == 200
        sid = init.headers["mcp-session-id"]
        headers["mcp-session-id"] = sid

        # The server advertises both capabilities in the handshake.
        handshake = _sse_payloads(init.text) or [init.json()]
        caps = handshake[0]["result"]["capabilities"]
        assert "resources" in caps and "prompts" in caps

        client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "method": "notifications/initialized",
        })

        listed = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {},
        })
        uris = {
            r["uri"]
            for payload in _sse_payloads(listed.text)
            for r in payload.get("result", {}).get("resources", [])
        }
        assert {"memee://canon", "memee://contexts", "memee://persona"} <= uris

        prompts = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 3, "method": "prompts/list", "params": {},
        })
        names = {
            p["name"]
            for payload in _sse_payloads(prompts.text)
            for p in payload.get("result", {}).get("prompts", [])
        }
        assert names == {"brief", "record_learnings", "persona"}

        read = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 4, "method": "resources/read",
            "params": {"uri": "memee://canon"},
        })
        bodies = [
            c["text"]
            for payload in _sse_payloads(read.text)
            for c in payload.get("result", {}).get("contents", [])
        ]
        assert any(CANON_TITLE in b for b in bodies)
