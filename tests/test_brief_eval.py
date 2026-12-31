"""``memee eval brief``: replay hook prompts, judge relevance, report precision.

Never calls a real LLM: ``brief_eval.judge_call`` (the one seam) and
``brief_eval.find_judge_endpoint`` are monkeypatched.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from click.testing import CliRunner
from sqlalchemy import inspect, text

from memee.engine import brief_eval as be
from memee.engine.hook_brief import route_hook_prompt
from memee.engine.llm_extract import Endpoint
from memee.engine.telemetry import BRIEFING_MARKER
from memee.storage.models import (
    AgentSession,
    MaturityLevel,
    Memory,
    MemoryType,
    Project,
    ProjectMemory,
    SearchEvent,
    utcnow,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in (
        "MEMEE_QUIET", "MEMEE_NO_CONSCIENCE", "MEMEE_NO_LAYER0", "MEMEE_NO_PINNED",
        "MEMEE_BRAIN", "MEMEE_BRIEF_MIN_SCORE", "MEMEE_BRIEF_PROMPT_MIN_TERMS",
        "MEMEE_BRIEF_FOREIGN_MIN_TERMS", "MEMEE_BRIEF_PROMPT_GATE",
        "MEMEE_BRIEF_PASTE_CHARS", "MEMEE_TELEMETRY", "MEMEE_SESSION",
        "CLAUDE_SESSION_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    # ``memee brief`` with a hook payload arms an in-process SIGALRM that
    # os._exit(0)s 8 s later -- inside pytest that silently ends the run.
    monkeypatch.setenv("MEMEE_BRIEF_HOOK_DEADLINE", "0")


def _event(session, prompt, *, actor="claude-code-hook", sid=None, days_ago=1,
           ranker=BRIEFING_MARKER):
    ev = SearchEvent(query_text=prompt, returned_count=0, latency_ms=0.0,
                     ranker_version=ranker, actor_agent=actor, session_id=sid,
                     created_at=utcnow() - timedelta(days=days_ago))
    session.add(ev)
    session.commit()
    return ev


def _mem(session, title, content, tags, project=None, mtype=MemoryType.PATTERN.value):
    m = Memory(type=mtype, title=title, content=content, tags=tags,
               confidence_score=0.8, maturity=MaturityLevel.VALIDATED.value)
    session.add(m)
    session.commit()
    if project is not None:
        session.add(ProjectMemory(project_id=project.id, memory_id=m.id))
        session.commit()
    return m


@pytest.fixture
def cli_db(db_engine, tmp_path, monkeypatch):
    """Point the CLI (``settings.db_path``) at the fixture's test DB."""
    from memee import config

    monkeypatch.setattr(config.settings, "db_path", tmp_path / "test.db")
    return db_engine


@pytest.fixture
def home(session, org, tmp_path):
    path = tmp_path / "home-proj"
    path.mkdir()
    p = Project(organization_id=org.id, name="HomeProj", path=str(path), stack=[], tags=[])
    other = Project(organization_id=org.id, name="Elsewhere", path=str(tmp_path / "elsewhere"),
                    stack=[], tags=[])
    session.add_all([p, other])
    session.commit()
    return p, other


# ── Sampling ───────────────────────────────────────────────────────────


class TestSampling:
    def _seed(self, session):
        for i in range(12):
            _event(session, f"refactor the importer module step {i}", sid=f"s{i}")
        _event(session, "refactor the importer module step 3", sid="dup")  # duplicate
        _event(session, "   ", sid="blank")                                  # empty
        _event(session, "", sid="sessionstart")
        _event(session, "not a hook prompt at all here", actor="cli")
        _event(session, "a search, not a briefing event", ranker="rrf_v1")
        _event(session, "ancient prompt from long ago", days_ago=90)

    def test_dedupes_drops_empty_and_non_hook(self, session):
        self._seed(session)
        samples, stats = be.sample_prompts(session, sample=0, seed=1,
                                           since=timedelta(days=30))
        prompts = [s.prompt for s in samples]
        assert len(prompts) == 12 == len(set(prompts))
        assert stats["events"] == 13 and stats["distinct_prompts"] == 12
        dup = next(s for s in samples if s.prompt.endswith("step 3"))
        assert dup.session_ids == ["s3", "dup"]

    def test_deterministic_per_seed(self, session):
        self._seed(session)
        a, _ = be.sample_prompts(session, sample=5, seed=7, since=timedelta(days=30))
        b, _ = be.sample_prompts(session, sample=5, seed=7, since=timedelta(days=30))
        c, _ = be.sample_prompts(session, sample=5, seed=8, since=timedelta(days=30))
        assert [s.prompt for s in a] == [s.prompt for s in b]
        assert [s.prompt for s in a] != [s.prompt for s in c]

    def test_since_window(self, session):
        self._seed(session)
        allp, _ = be.sample_prompts(session, sample=0, seed=1, since=None)
        assert any(s.prompt.startswith("ancient") for s in allp)

    def test_parse_since(self):
        assert be.parse_since("30d") == timedelta(days=30)
        assert be.parse_since("12h") == timedelta(hours=12)
        assert be.parse_since("2w") == timedelta(weeks=2)
        assert be.parse_since("") is None
        with pytest.raises(ValueError):
            be.parse_since("soon")

    def test_project_recovery_transcript_then_agent_session(self, session, tmp_path):
        _event(session, "prompt resolved by transcript file", sid="t-1")
        _event(session, "prompt resolved by agent session row", sid="a-1")
        _event(session, "prompt nobody can place anywhere", sid="x-1")
        _event(session, "prompt without any session id", sid=None)
        session.add(AgentSession(id="a-1", source_agent="session-learn", project="/work/beta"))
        session.commit()
        root = tmp_path / "transcripts"
        (root / "slug").mkdir(parents=True)
        (root / "slug" / "t-1.jsonl").write_text(
            json.dumps({"type": "user", "cwd": "/work/alpha", "sessionId": "t-1"}) + "\n")

        samples, stats = be.sample_prompts(session, sample=0, seed=1, since=None,
                                           transcripts=be.transcript_index(root))
        by = {s.prompt: (s.project_path, s.project_source) for s in samples}
        assert by["prompt resolved by transcript file"] == ("/work/alpha", "transcript")
        assert by["prompt resolved by agent session row"] == ("/work/beta", "agent_session")
        assert by["prompt nobody can place anywhere"] == (None, "none")
        assert by["prompt without any session id"] == (None, "none")
        assert stats["population_project_source"] == {
            "transcript": 1, "agent_session": 1, "none": 2}


# ── Replay ─────────────────────────────────────────────────────────────


def _row_counts(engine) -> dict[str, int]:
    names = [n for n in inspect(engine).get_table_names()
             if not n.startswith("memories_fts")]
    with engine.connect() as c:
        return {n: c.execute(text(f'SELECT COUNT(*) FROM "{n}"')).scalar() for n in names}


class TestReplay:
    def test_replay_is_read_only_and_routes(self, session, db_engine, home):
        p, other = home
        m = _mem(session, "Pytest fixtures leak database sessions",
                 "Close the session in the fixture teardown or the database "
                 "connection leaks between tests.", ["pytest", "database"], project=p)
        _event(session, "pytest fixtures leak database sessions again", sid="r1")
        _event(session, "ok díky", sid="r2")
        samples, _ = be.sample_prompts(session, sample=0, seed=1, since=None)
        for s in samples:
            s.project_path = p.path
            s.project_source = "transcript"

        before = _row_counts(db_engine)
        replays = be.replay_all(db_engine, samples, mode="fast", budget=200)
        after = _row_counts(db_engine)
        assert before == after

        by = {r.sample.prompt: r for r in replays}
        routed = by["pytest fixtures leak database sessions again"].routed
        assert [b.memory_id for b in routed] == [m.id]
        assert routed[0].layer == "L1" and routed[0].scope == "own"
        assert by["ok díky"].silent and not by["ok díky"].bullets

    def test_foreign_scope_label(self, session, db_engine, home):
        p, other = home
        m = _mem(session, "Pytest fixtures leak database sessions in Elsewhere",
                 "Close the session.", ["pytest", "database"], project=other)
        with be.read_only_session(db_engine) as ro:
            scope = be._scope_fn(ro, p.path)
            assert scope(ro.get(Memory, m.id)) == "foreign"
            assert be._scope_fn(ro, None)(ro.get(Memory, m.id)) == "no-home"

    def test_matches_the_cli_hook_path(self, session, cli_db, home, monkeypatch):
        """``route_hook_prompt`` must show what ``memee brief`` from the hook shows."""
        from memee import cli as cli_mod
        from memee.engine.telemetry import parse_briefing_bullets

        p, _ = home
        _mem(session, "Pytest fixtures leak database sessions",
             "Close the session in teardown.", ["pytest", "database"], project=p)
        _mem(session, "Database migrations need a pytest smoke test",
             "Run alembic upgrade in CI.", ["database", "pytest"], project=p)
        prompt = "pytest database fixtures keep leaking sessions"
        monkeypatch.setattr(cli_mod, "_gather_prepends", lambda **kw: [])
        payload = {"prompt": prompt, "session_id": "parity-1", "cwd": p.path,
                   "hook_event_name": "UserPromptSubmit"}
        res = CliRunner().invoke(
            cli_mod.cli,
            ["brief", "--project", p.path, "--budget", "200", "--format", "compact", "--fast"],
            input=json.dumps(payload),
        )
        assert res.exit_code == 0, res.output
        with be.read_only_session(cli_db) as ro:
            hb = route_hook_prompt(ro, p.path, prompt, budget=200, fast=True)
        cli_refs = [(b["layer"], b["ref"]) for b in parse_briefing_bullets(res.output)]
        assert cli_refs and cli_refs == [(b["layer"], b["ref"]) for b in hb.bullets]


# ── Judge + cache ──────────────────────────────────────────────────────


def _replay(prompt, bullets, source="transcript", silent=False):
    s = be.PromptSample(prompt=prompt, project_path="/w/p", project_source=source)
    return be.Replay(sample=s, task=prompt, silent=silent, bullets=bullets)


def _b(mid, layer="L1", scope="own", bh="h", title=None):
    return be.Bullet(layer=layer, ref=mid[:8], memory_id=mid, title=title or f"title {mid}",
                     body_hash=bh, scope=scope, judged_layer=layer not in be.ALWAYS_ON)


EP = Endpoint(base_url="http://127.0.0.1:1/v1", model="judge-m")


class TestJudge:
    def test_parse_verdict(self):
        assert be.parse_verdict('{"relevant": true, "why": "x"}') == (True, "x")
        assert be.parse_verdict('thinking...\n```json\n{"relevant": false, "why": "no"}\n```') \
            == (False, "no")
        for bad in ("", "yes", '{"relevant": "maybe"}', '{"why": "x"}', '{"relevant": 1}', None):
            assert be.parse_verdict(bad) == (None, "")

    def test_cache_hit_and_miss(self, tmp_path, monkeypatch):
        calls = []

        def fake(msgs, endpoint, timeout=None):
            calls.append(msgs[-1]["content"])
            return '{"relevant": true, "why": "ok"}'

        monkeypatch.setattr(be, "judge_call", fake)
        path = tmp_path / "c.jsonl"
        reps = [_replay("prompt one here", [_b("m1"), _b("m2"), _b("m0", layer="L0")]),
                _replay("prompt two here", [_b("m1")])]
        v1 = be.judge(reps, endpoint=EP, cache=be.VerdictCache(path))
        assert len(calls) == 3                     # L0 is never judged
        assert all(v["relevant"] is True for v in v1.values())

        v2 = be.judge(reps, endpoint=EP, cache=be.VerdictCache(path))
        assert len(calls) == 3 and all(v["cached"] for v in v2.values())

        reps[0].bullets[0].body_hash = "changed"    # memory body edited → miss
        be.judge(reps, endpoint=EP, cache=be.VerdictCache(path))
        assert len(calls) == 4
        other = Endpoint(base_url=EP.base_url, model="another-judge")
        be.judge(reps, endpoint=other, cache=be.VerdictCache(path))
        assert len(calls) == 7                      # new judge model → all miss

    def test_malformed_and_errors_are_unjudged_and_not_cached(self, tmp_path, monkeypatch):
        replies = iter(["not json", RuntimeError("down"), '{"relevant": false, "why": "x"}'])

        def fake(msgs, endpoint, timeout=None):
            r = next(replies)
            if isinstance(r, Exception):
                raise r
            return r

        monkeypatch.setattr(be, "judge_call", fake)
        path = tmp_path / "c.jsonl"
        reps = [_replay("p one two", [_b("a"), _b("b"), _b("c")])]
        v = be.judge(reps, endpoint=EP, cache=be.VerdictCache(path), workers=1)
        assert [v[(0, i)]["relevant"] for i in range(3)] == [None, None, False]
        assert len(be.VerdictCache(path).data) == 1
        rep = be.build_report(reps, v)
        assert rep["precision"]["judged"] == 1
        assert rep["precision"]["unjudged"] == 2
        assert rep["precision"]["precision"] == 0.0


# ── Report ─────────────────────────────────────────────────────────────


class TestReport:
    def test_math(self):
        reps = [
            _replay("p1", [_b("m1"), _b("m2", layer="L1w", scope="foreign")]),
            _replay("p2", [_b("m1"), _b("m3", scope="foreign"), _b("m9", layer="L0")]),
            _replay("p3", [], silent=True),
            _replay("p4", [], source="none"),
        ]
        verdicts = {
            (0, 0): {"relevant": True}, (0, 1): {"relevant": False},
            (1, 0): {"relevant": False}, (1, 1): {"relevant": None},
        }
        r = be.build_report(reps, verdicts)
        assert r["prompts_sampled"] == 4
        assert r["prompts_with_routed_bullet"] == 2
        assert r["silent_rate"] == 0.5
        assert r["silent_by_chitchat_gate"] == 1
        assert r["routed_bullets_total"] == 4
        assert r["routed_bullets_by_layer"] == {"L1": 3, "L1w": 1}
        assert r["always_on_bullets_by_layer"] == {"L0": 1}
        p = r["precision"]
        assert (p["relevant"], p["judged"], p["unjudged"]) == (1, 3, 1)
        assert p["precision"] == round(1 / 3, 4)
        assert p["by_layer"]["L1"]["precision"] == 0.5
        assert p["by_layer"]["L1w"]["precision"] == 0.0
        assert p["by_scope"]["own"]["precision"] == 0.5
        assert p["by_scope"]["foreign"]["judged"] == 1
        assert p["by_scope"]["foreign"]["unjudged"] == 1
        assert r["prompts_with_relevant_bullet"] == 1
        worst = r["worst_offenders"]
        assert {w["memory_id"] for w in worst} == {"m1", "m2"}
        m1 = next(w for w in worst if w["memory_id"] == "m1")
        assert (m1["shown"], m1["not_relevant"]) == (2, 1)
        assert "Precision" in be.format_report(r)

    def test_volume_only_without_verdicts(self):
        r = be.build_report([_replay("p1", [_b("m1")])], None)
        assert r["precision"] is None
        assert "NOT MEASURED" in be.format_report(r)

    def test_dump_rows(self):
        reps = [_replay("p1", [_b("m1")]), _replay("p2", [], silent=True)]
        rows = list(be.iter_pairs(reps, {(0, 0): {"relevant": True, "why": "w"}}))
        assert rows[0]["memory_id"] == "m1" and rows[0]["relevant"] is True
        assert rows[1]["memory_id"] is None and rows[1]["silent"] is True


# ── CLI ────────────────────────────────────────────────────────────────


class TestCli:
    def test_no_endpoint_exits_nonzero_without_verdicts(self, session, cli_db, monkeypatch, tmp_path):
        from memee import cli as cli_mod

        _event(session, "pytest database fixtures leaking", sid="c1")
        monkeypatch.setattr(be, "find_judge_endpoint", lambda **kw: None)
        called = []
        monkeypatch.setattr(be, "judge_call", lambda *a, **k: called.append(1))
        res = CliRunner().invoke(cli_mod.cli, ["eval", "brief", "--cache",
                                               str(tmp_path / "c.jsonl")])
        assert res.exit_code == 2
        assert "NOT measured" in res.output
        assert not called and not (tmp_path / "c.jsonl").exists()

    def test_no_judge_json_and_dump(self, session, cli_db, monkeypatch, tmp_path):
        from memee import cli as cli_mod

        _event(session, "pytest database fixtures leaking", sid="c1")
        monkeypatch.setattr(be, "find_judge_endpoint",
                            lambda **kw: pytest.fail("--no-judge must not probe"))
        dump = tmp_path / "pairs.jsonl"
        res = CliRunner().invoke(cli_mod.cli, ["eval", "brief", "--no-judge", "--json",
                                               "--since", "", "--dump", str(dump)])
        assert res.exit_code == 0, res.output
        rep = json.loads(res.output)
        assert rep["prompts_sampled"] == 1 and rep["precision"] is None
        assert dump.exists()
