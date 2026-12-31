"""Who reads the memory, and which briefing layer earns its tokens.

``memee adoption`` showed every read as ``cli`` (MCP and hook reads were
never attributed) and could not say which layer of a briefing was ever used.
These tests pin:

* ``provenance.resolve_actor`` order: MEMEE_AGENT > ambient (hook) > MCP
  clientInfo > ``cli``;
* search + briefing events carry that actor and a session id;
* ``memee brief`` from a hook payload is ``claude-code-hook``;
* the per-layer ledger (``briefing_bullets``) and ``adoption --layers``;
* the per-prompt trim: no re-injection of a non-critical bullet within a
  session window, criticals always stay, bullet cap, env switches.
"""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from memee import cli as cli_mod
from memee import provenance
from memee.engine import brief_trim, telemetry
from memee.engine.search import search_memories
from memee.storage.models import (
    BriefingBullet,
    MaturityLevel,
    Memory,
    MemoryType,
    SearchEvent,
    utcnow,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("MEMEE_AGENT", "MEMEE_SESSION", "CLAUDE_SESSION_ID",
                "MEMEE_QUIET", "MEMEE_TELEMETRY", brief_trim.DEDUPE_ENV,
                brief_trim.MAX_BULLETS_ENV):
        monkeypatch.delenv(var, raising=False)
    provenance.clear_ambient_actor()
    yield
    provenance.clear_ambient_actor()


def _fake_mcp(monkeypatch, name="codex-mcp-client", http_session=""):
    headers = {"mcp-session-id": http_session} if http_session else {}
    ctx = SimpleNamespace(
        session=SimpleNamespace(
            client_params=SimpleNamespace(clientInfo=SimpleNamespace(name=name))
        ),
        request_context=SimpleNamespace(
            request_id="7", request=SimpleNamespace(headers=headers)
        ),
    )
    server = SimpleNamespace(get_context=lambda: ctx)
    monkeypatch.setattr(provenance, "_mcp_server_if_loaded", lambda: server)


# ── resolve_actor ────────────────────────────────────────────────────


def test_default_actor_is_cli():
    assert provenance.resolve_actor() == ("cli", "")


def test_mcp_client_name_is_the_actor(monkeypatch):
    _fake_mcp(monkeypatch, "gemini-cli")
    assert provenance.resolve_actor()[0] == "gemini-cli"


def test_http_connector_session_header_is_the_session(monkeypatch):
    _fake_mcp(monkeypatch, "claude-ai", http_session="abc123")
    assert provenance.resolve_actor() == ("claude-ai", "abc123")


def test_env_agent_beats_mcp_and_ambient(monkeypatch):
    _fake_mcp(monkeypatch, "codex-mcp-client")
    provenance.set_ambient_actor("claude-code-hook")
    monkeypatch.setenv("MEMEE_AGENT", "fleet-7")
    assert provenance.resolve_actor()[0] == "fleet-7"


def test_ambient_beats_mcp(monkeypatch):
    _fake_mcp(monkeypatch, "codex-mcp-client")
    provenance.set_ambient_actor("claude-code-hook", "s-1")
    assert provenance.resolve_actor() == ("claude-code-hook", "s-1")


def test_is_hook_payload():
    assert provenance.is_hook_payload({"hook_event_name": "UserPromptSubmit"})
    assert provenance.is_hook_payload({"session_id": "s", "transcript_path": "/x"})
    assert not provenance.is_hook_payload({})
    assert not provenance.is_hook_payload({"prompt": "hi"})
    assert not provenance.is_hook_payload("nope")


# ── search events carry the real actor ───────────────────────────────


@pytest.fixture
def corpus(session):
    session.add(Memory(
        type=MemoryType.PATTERN.value,
        title="Use timeout on API calls",
        content="Always pass timeout=10 to requests.get to avoid hanging.",
        tags=["python", "api"],
        confidence_score=0.9,
        maturity=MaturityLevel.VALIDATED.value,
    ))
    session.commit()


def test_mcp_search_is_attributed_to_the_client(session, corpus, monkeypatch):
    _fake_mcp(monkeypatch, "claude-code")
    search_memories(session, "timeout api calls")
    ev = session.query(SearchEvent).order_by(SearchEvent.created_at.desc()).first()
    assert ev.actor_agent == "claude-code"


def test_cli_search_stays_cli(session, corpus):
    search_memories(session, "timeout api calls")
    ev = session.query(SearchEvent).first()
    assert ev.actor_agent == "cli"


# ── layer ledger ─────────────────────────────────────────────────────

SAMPLE = """\
Critical anti-patterns:
  • [CRITICAL] [mem:aaaa1111] Never commit secrets
  → [mem:bbbb2222 · canon 90%] Pinned policy
Open contexts:
  ○ Half-done migration — 2h ago [ctx:cccc3333]
  ◇ 269 lessons waiting in staging — memee stage list
  ? [mem:dddd4444] Re-check this
Known failures for this task:
  ⚠ Retry bug [mem:eeee5555]
  ✓ [mem:ffff6666 · tested 60%] Routed pattern — body
  [HIGH] [mem:abab7777] Routed warning
[12 memories — memee search <query> for more]
[~100 tokens / 200 budget]
"""


def test_parse_briefing_bullets_tags_every_layer():
    got = {(b["layer"], b["kind"], b["ref"]) for b in telemetry.parse_briefing_bullets(SAMPLE)}
    assert got == {
        ("L0", "mem", "aaaa1111"),
        ("L0.5", "mem", "bbbb2222"),
        ("L0.6", "ctx", "cccc3333"),
        ("L0.65", "", ""),
        ("L0.7", "mem", "dddd4444"),
        ("L0.8", "mem", "eeee5555"),
        ("L1", "mem", "ffff6666"),
        ("L1w", "mem", "abab7777"),
    }


def _mem(session, hash8, title):
    m = Memory(
        id=hash8 + "-0000-0000-0000-000000000000",
        type=MemoryType.PATTERN.value, title=title,
        content="body of " + title, tags=["x"],
        confidence_score=0.8, maturity=MaturityLevel.TESTED.value,
    )
    session.add(m)
    session.commit()
    return m


def test_briefing_event_persists_layer_ledger(session):
    m = _mem(session, "ffff6666", "Routed pattern")
    eid = telemetry.record_briefing_event(
        session, "task", 3, briefing_text=SAMPLE, session_id="S1",
        agent="claude-code-hook",
    )
    assert eid
    ev = session.query(SearchEvent).filter_by(id=eid).one()
    assert (ev.actor_agent, ev.session_id) == ("claude-code-hook", "S1")
    rows = session.query(BriefingBullet).filter_by(event_id=eid).all()
    assert {r.layer for r in rows} == {
        "L0", "L0.5", "L0.6", "L0.65", "L0.7", "L0.8", "L1", "L1w"}
    l1 = [r for r in rows if r.layer == "L1"][0]
    assert l1.memory_id == m.id          # short hash resolved to the full id
    ctx = [r for r in rows if r.layer == "L0.6"][0]
    assert ctx.memory_id is None and ctx.ref == "cccc3333"
    assert all(r.tokens >= 1 for r in rows)


def test_mcp_briefing_event_gets_client_actor(session, monkeypatch):
    _fake_mcp(monkeypatch, "codex-mcp-client")
    eid = telemetry.record_briefing_event(session, "t", 0, briefing_text="")
    assert session.query(SearchEvent).filter_by(id=eid).one().actor_agent == \
        "codex-mcp-client"


def test_outcome_snapshots_stay_routed_only(session):
    """The ledger must not widen what outcome learning can credit."""
    from memee.storage.models import SearchRankingSnapshot

    for h, t in (("aaaa1111", "a"), ("bbbb2222", "b"), ("ffff6666", "f")):
        _mem(session, h, f"Memory {t} title long")
    eid = telemetry.record_briefing_event(session, "t", 3, briefing_text=SAMPLE)
    snap = {r.memory_id[:8] for r in
            session.query(SearchRankingSnapshot).filter_by(event_id=eid)}
    assert snap == {"ffff6666"}


# ── adoption --layers ────────────────────────────────────────────────


def test_layer_usage_counts_shown_and_used(session):
    from memee.engine.layer_stats import layer_usage
    from memee.storage.audit import ACTION_VALIDATE_IMPLICIT, log_event

    m = _mem(session, "ffff6666", "Routed pattern")
    telemetry.record_briefing_event(
        session, "t", 1, briefing_text="  ✓ [mem:ffff6666] Routed pattern",
        session_id="S1")
    telemetry.record_briefing_event(
        session, "t", 1, briefing_text="  ✓ [mem:ffff6666] Routed pattern",
        session_id="OTHER")
    log_event(session, ACTION_VALIDATE_IMPLICIT, m, actor_session="S1")
    session.commit()

    data = layer_usage(session, utcnow() - timedelta(days=1))
    d = data["layers"]["L1"]
    # validate_implicit is blanket outcome credit: credited, not proven.
    assert (d["shown"], d["proven"], d["credited"], d["distinct"]) == (2, 0, 1, 1)
    assert data["briefs"] == 2


def test_adoption_layers_cli(db_engine, monkeypatch):
    from memee.storage import database
    from memee.storage.database import get_session

    monkeypatch.setattr(database, "init_db", lambda engine=None: db_engine)
    s = get_session(db_engine)
    _mem(s, "ffff6666", "Routed pattern")
    telemetry.record_briefing_event(
        s, "t", 1, briefing_text=SAMPLE, session_id="S1")
    s.close()
    out = CliRunner().invoke(cli_mod.cli, ["adoption", "--layers"])
    assert out.exit_code == 0, out.output
    assert "BRIEFING LAYERS" in out.output
    for layer in ("L0", "L0.5", "L0.6", "L0.7", "L0.8", "L1"):
        assert layer in out.output


# ── hook attribution + per-prompt trim, end to end ───────────────────

CRIT = "  • [CRITICAL] [mem:aaaa1111] Never commit secrets"
ROUTED = "  ✓ [mem:ffff6666 · tested 60%] Routed pattern — body"
CTX = "  ○ Half-done migration — 2h ago [ctx:cccc3333]"
STAGING = "  ◇ 269 lessons waiting in staging — memee stage list"


def _brief(monkeypatch, tmp_path, session_id, raw, prompt="migrate the ledger schema"):
    import memee.engine.router as router

    monkeypatch.setattr(router, "smart_briefing", lambda *a, **k: raw)
    payload = {"prompt": prompt, "session_id": session_id,
               "transcript_path": "/x.jsonl", "cwd": str(tmp_path),
               "hook_event_name": "UserPromptSubmit"}
    res = CliRunner().invoke(
        cli_mod.cli,
        ["brief", "--project", str(tmp_path), "--format", "compact",
         "--budget", "400", "--fast"],
        input=json.dumps(payload),
    )
    assert res.exit_code == 0, res.output
    return res.output


@pytest.fixture
def cli_db(db_engine, monkeypatch, tmp_path):
    monkeypatch.setenv("MEMEE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MEMEE_NO_BRIEF_ARCHIVE", "1")
    from memee.storage import database

    # Settings are cached at import, so the CLI would otherwise talk to the
    # suite-wide DB; hand it this test's engine instead.
    monkeypatch.setattr(database, "init_db", lambda engine=None: db_engine)
    monkeypatch.setattr(database, "init_db_fast", lambda engine=None: db_engine)
    return db_engine


def test_hook_brief_is_attributed_to_the_hook(cli_db, monkeypatch, tmp_path):
    from memee.storage.database import get_session

    _brief(monkeypatch, tmp_path, "sess-A", "\n".join([CRIT, ROUTED]))
    s = get_session(cli_db)
    ev = s.query(SearchEvent).filter_by(ranker_version="briefing").one()
    assert ev.actor_agent == "claude-code-hook"
    assert ev.session_id == "sess-A"
    s.close()


def test_human_brief_stays_cli(cli_db, monkeypatch, tmp_path):
    import memee.engine.router as router
    from memee.storage.database import get_session

    monkeypatch.setattr(router, "smart_briefing", lambda *a, **k: ROUTED)
    res = CliRunner().invoke(
        cli_mod.cli, ["brief", "--project", str(tmp_path), "--task", "x",
                      "--format", "compact", "--fast"])
    assert res.exit_code == 0, res.output
    s = get_session(cli_db)
    ev = s.query(SearchEvent).filter_by(ranker_version="briefing").one()
    assert ev.actor_agent == "cli"
    s.close()


def test_second_prompt_in_session_drops_repeats_but_keeps_critical(
        cli_db, monkeypatch, tmp_path):
    raw = "\n".join([CRIT, CTX, STAGING, ROUTED])
    first = _brief(monkeypatch, tmp_path, "sess-B", raw)
    for line in (CRIT, CTX, STAGING, ROUTED):
        assert line.strip() in first
    second = _brief(monkeypatch, tmp_path, "sess-B", raw)
    assert CRIT.strip() in second                 # critical layer is never trimmed
    assert "Routed pattern" not in second         # already shown this session
    assert "Half-done migration" not in second
    assert "lessons waiting in staging" not in second
    assert "memee cite" not in second             # footer taught once


def test_other_session_is_not_deduped(cli_db, monkeypatch, tmp_path):
    raw = "\n".join([CRIT, ROUTED])
    _brief(monkeypatch, tmp_path, "sess-C", raw)
    other = _brief(monkeypatch, tmp_path, "sess-D", raw)
    assert "Routed pattern" in other


def test_dedupe_env_zero_disables(cli_db, monkeypatch, tmp_path):
    monkeypatch.setenv(brief_trim.DEDUPE_ENV, "0")
    raw = "\n".join([CRIT, ROUTED])
    _brief(monkeypatch, tmp_path, "sess-E", raw)
    again = _brief(monkeypatch, tmp_path, "sess-E", raw)
    assert "Routed pattern" in again


def test_dedupe_window_expires(cli_db, monkeypatch, tmp_path):
    from memee.storage.database import get_session

    raw = "\n".join([CRIT, ROUTED])
    _brief(monkeypatch, tmp_path, "sess-F", raw)
    s = get_session(cli_db)
    for ev in s.query(SearchEvent).filter_by(ranker_version="briefing"):
        ev.created_at = utcnow() - timedelta(minutes=45)
    s.commit()
    s.close()
    later = _brief(monkeypatch, tmp_path, "sess-F", raw)
    assert "Routed pattern" in later


def test_per_prompt_bullet_cap_is_env_tunable(cli_db, monkeypatch, tmp_path):
    raw = "\n".join(
        f"  ✓ [mem:{i:04d}aaaa] Routed pattern number {i}" for i in range(1, 8))
    monkeypatch.setenv(brief_trim.MAX_BULLETS_ENV, "2")
    out = _brief(monkeypatch, tmp_path, "sess-G", raw)
    assert out.count("[mem:") == 2


def test_default_per_prompt_cap_is_below_session_start_cap():
    assert brief_trim.max_bullets(per_prompt=True) < brief_trim.max_bullets(False)
    assert brief_trim.max_bullets(per_prompt=False) == 7


def test_drop_repeated_never_touches_critical():
    seen = {brief_trim.seen_key("L0", "aaaa1111"), brief_trim.seen_key("L1", "ffff6666")}
    out, dropped = brief_trim.drop_repeated("\n".join([CRIT, ROUTED]), seen)
    assert dropped == 1 and CRIT in out and "Routed pattern" not in out


def test_real_mcp_server_outside_a_request_falls_back_to_cli():
    import memee.mcp_server  # noqa: F401  (registers the real server)

    assert provenance.resolve_actor() == ("cli", "")
