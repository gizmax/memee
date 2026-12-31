"""`memee consolidate`: a cluster of variants becomes one rule.

No real LLM (``consolidate.call_llm`` is monkeypatched) and no embedding
model (vectors are hand-made; ``embed_memory_text`` is patched).
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

import pytest

from memee.engine import consolidate, router
from memee.engine import search as search_mod
from memee.engine.confidence import evaluate_maturity
from memee.storage.models import AuditEvent, Memory, Project, ProjectMemory


def _vec(cos: float, axis: int = 1) -> list[float]:
    v = [0.0, 0.0, 0.0, 0.0]
    v[0] = cos
    v[axis] = math.sqrt(max(0.0, 1 - cos * cos))
    return v


def _mem(session, title, emb, *, day=0, sess=None, type_="lesson", realm=None,
         link=None, tags=("shell", "approval")):
    m = Memory(type=type_, title=title,
               content=f"{title}. WHY: it cost a retry. WHEN: every shell call.",
               tags=list(tags), embedding=emb, source_session=sess,
               created_at=datetime(2026, 11, 1) + timedelta(days=day))
    if realm:
        m.realm = realm
    session.add(m)
    session.flush()
    if link is not None:
        session.add(ProjectMemory(project_id=link.id, memory_id=m.id))
    session.commit()
    return m


@pytest.fixture
def env(session, monkeypatch):
    for var in ("MEMEE_CONSOLIDATE_MIN_COS", "MEMEE_CONSOLIDATE_MIN_SIZE",
                "MEMEE_CONSOLIDATE_MAX_PER_RUN", "MEMEE_DREAM_CONSOLIDATE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("memee.engine.embeddings.embed_memory_text",
                        lambda *a, **k: _vec(0.99))
    return session


@pytest.fixture
def variants(env):
    s = env
    return [
        _mem(s, "Compound shell commands trip the approval prompt", _vec(1.0), day=0, sess="s1"),
        _mem(s, "Heredoc plus python in one call is refused", _vec(0.95), day=1, sess="s2"),
        _mem(s, "Braces with quotes make the shell tool ask", _vec(0.9), day=2, sess="s3"),
        _mem(s, "Chained exports are rejected as unverifiable", _vec(0.88), day=2, sess="s3"),
    ]


def _rule(members, **kw):
    rule = {"members": [m.id[:8] for m in members], "type": "pattern",
            "title": "One shell call does one thing",
            "content": "When calling the shell tool, send one simple command per "
                       "call, because compound forms trip the approval prompt.",
            "trigger": None, "consequence": None, "scope": "general"}
    rule.update(kw)
    return json.dumps({"rule": rule})


def test_clusters_are_stars_of_one_realm(env, variants):
    s = env
    _mem(s, "Unrelated note about invoice numbering", _vec(0.1, axis=2))
    _mem(s, "A private variant about the shell prompt", _vec(0.97), realm="personal")
    _mem(s, "A decision about shell calls", _vec(0.97), type_="decision")
    clusters = consolidate.find_clusters(s)
    assert len(clusters) == 1
    assert {m.id for m in clusters[0]} == {m.id for m in variants}
    assert clusters[0][0].id == variants[0].id or len(clusters[0]) == 4


def test_two_notes_are_not_a_cluster(env):
    _mem(env, "Compound shell commands trip the approval prompt", _vec(1.0))
    _mem(env, "Heredoc plus python in one call is refused", _vec(0.95))
    assert consolidate.find_clusters(env) == []


def test_dry_run_writes_nothing(env, variants, monkeypatch):
    monkeypatch.setattr(consolidate, "call_llm", lambda msgs, **kw: _rule(variants))
    rep = consolidate.consolidate(env)
    assert (rep.clusters, rep.rules, rep.members_folded, rep.applied) == (1, 1, 4, False)
    env.expire_all()
    assert env.query(Memory).count() == 4
    assert all("consolidated_into" not in (m.context or {}) for m in env.query(Memory))
    assert env.query(AuditEvent).filter_by(action="consolidate").count() == 0


def test_apply_writes_the_rule_and_folds_the_members(env, variants, monkeypatch):
    seen = {}

    def fake(msgs, **kw):
        seen["user"] = msgs[1]["content"]
        return _rule(variants[:3])

    monkeypatch.setattr(consolidate, "call_llm", fake)
    rep = consolidate.consolidate(env, apply=True)
    assert rep.rules == 1 and rep.members_folded == 3
    assert variants[0].id[:8] in seen["user"]
    env.expire_all()
    rule = env.query(Memory).filter(Memory.title == "One shell call does one thing").one()
    ctx = rule.context
    assert set(ctx["consolidated_from"]) == {m.id for m in variants[:3]}
    assert ctx["derivations"] == {"sessions": 3, "days": 3, "projects": 0, "members": 3}
    assert ctx["applies_to"] == "general"
    assert rule.source_type == "llm" and rule.type == "pattern"
    assert rule.maturity == "tested" and evaluate_maturity(rule) == "tested"
    assert rule.embedding
    for m in variants[:3]:
        got = env.get(Memory, m.id)
        assert got.context["consolidated_into"] == rule.id
        assert got.deprecated_at is None and got.content == m.content
    assert "consolidated_into" not in (env.get(Memory, variants[3].id).context or {})
    assert env.query(AuditEvent).filter_by(action="consolidate").count() == 4
    # Members and the rule are out of the pool: nothing left to cluster.
    assert consolidate.find_clusters(env) == []


def test_few_derivations_stay_a_hypothesis(env, monkeypatch):
    s = env
    ms = [_mem(s, f"Variant {i} of the shell prompt lesson", _vec(1 - i * 0.03),
               day=0, sess="same") for i in range(3)]
    monkeypatch.setattr(consolidate, "call_llm", lambda msgs, **kw: _rule(ms))
    consolidate.consolidate(s, apply=True)
    rule = s.query(Memory).filter(Memory.title == "One shell call does one thing").one()
    assert rule.context["derivations"]["sessions"] == 1
    assert rule.maturity == "hypothesis" and evaluate_maturity(rule) == "hypothesis"


def test_anti_pattern_rule_and_project_scope(env, org, monkeypatch):
    s = env
    p = Project(organization_id=org.id, name="ShelfApp", path="/repos/shelfapp")
    s.add(p)
    s.commit()
    ms = [_mem(s, f"Shelf grid variant number {i} stretches", _vec(1 - i * 0.03),
               day=i, sess=f"s{i}", link=p) for i in range(3)]
    monkeypatch.setattr(consolidate, "call_llm", lambda msgs, **kw: _rule(
        ms, type="anti_pattern", trigger="resizing the shelf grid",
        consequence="tiles stretch", scope="project"))
    consolidate.consolidate(s, apply=True)
    rule = s.query(Memory).filter(Memory.title == "One shell call does one thing").one()
    assert rule.type == "anti_pattern"
    assert rule.anti_pattern.trigger == "resizing the shelf grid"
    assert rule.anti_pattern.severity in ("medium", "high")
    assert [pm.project_id for pm in rule.projects] == [p.id]
    assert rule.context["applies_to"] == "project"


@pytest.mark.parametrize("reply", [
    json.dumps({"rule": None}),
    "not json at all",
    json.dumps({"rule": {"members": ["deadbeef"], "title": "A rule nobody asked about",
                         "content": "x" * 60}}),
])
def test_no_rule_or_garbage_changes_nothing(env, variants, monkeypatch, reply):
    calls = []
    monkeypatch.setattr(consolidate, "call_llm",
                        lambda msgs, **kw: calls.append(1) or reply)
    rep = consolidate.consolidate(env, apply=True)
    assert rep.rules == 0
    env.expire_all()
    assert env.query(Memory).count() == 4
    assert all("consolidated_into" not in (m.context or {}) for m in env.query(Memory))
    # A "no rule" verdict is remembered; an unparseable reply is retried.
    consolidate.consolidate(env, apply=True)
    assert len(calls) == (2 if rep.unparsed else 1)


def test_a_failing_endpoint_changes_nothing(env, variants, monkeypatch):
    def boom(msgs, **kw):
        raise RuntimeError("endpoint down")

    monkeypatch.setattr(consolidate, "call_llm", boom)
    rep = consolidate.consolidate(env, apply=True)
    assert rep.failed == 1 and rep.rules == 0


def test_undo_releases_the_members(env, variants, monkeypatch):
    monkeypatch.setattr(consolidate, "call_llm", lambda msgs, **kw: _rule(variants))
    consolidate.consolidate(env, apply=True)
    rule = env.query(Memory).filter(Memory.title == "One shell call does one thing").one()
    assert consolidate.undo(env, rule) == 4
    env.commit()
    env.expire_all()
    assert env.get(Memory, rule.id).deprecated_at is not None
    assert all("consolidated_into" not in (env.get(Memory, m.id).context or {})
               for m in variants)
    with pytest.raises(ValueError):
        consolidate.undo(env, env.get(Memory, variants[0].id))


def test_router_shows_the_rule_not_the_variants(env, tmp_path, monkeypatch):
    s = env
    monkeypatch.setenv("MEMEE_RERANK", "0")
    monkeypatch.setenv("MEMEE_TELEMETRY", "0")
    ms = [_mem(s, f"Shell approval prompt variant {i} for compound commands",
               _vec(1 - i * 0.03), day=i, sess=f"s{i}", type_="pattern") for i in range(3)]
    monkeypatch.setattr(consolidate, "call_llm", lambda msgs, **kw: _rule(
        ms, title="Shell approval prompt: one compound-free command per call"))
    consolidate.consolidate(s, apply=True)
    search_mod._invalidate_embedding_cache()
    out = router.smart_briefing(s, str(tmp_path / "proj"),
                                task="shell approval prompt compound commands",
                                token_budget=800, use_vectors=False)
    assert "one compound-free command per call" in out
    assert "variant 0" not in out and "variant 2" not in out
    # Explicit search still finds a variant.
    hits = search_mod.search_memories(s, "shell approval prompt variant", use_vectors=False)
    assert any(h["memory"].id == ms[0].id for h in hits)


def test_dream_pass_is_capped_and_needs_a_live_endpoint(env, variants, monkeypatch):
    monkeypatch.setattr(consolidate, "live_endpoint", lambda: None)
    assert consolidate.consolidate_if_alive(env)["endpoint_down"] is True
    monkeypatch.setattr(consolidate, "live_endpoint", lambda: object())
    monkeypatch.setattr(consolidate, "call_llm", lambda msgs, **kw: _rule(variants))
    monkeypatch.setenv("MEMEE_CONSOLIDATE_MAX_PER_RUN", "0")
    assert consolidate.consolidate_if_alive(env)["rules"] == 0
    monkeypatch.setenv("MEMEE_CONSOLIDATE_MAX_PER_RUN", "5")
    res = consolidate.consolidate_if_alive(env)
    assert (res["rules"], res["folded"]) == (1, 4)
    assert consolidate.consolidate_if_alive(env) == {
        "endpoint_down": False, "rules": 0, "folded": 0}


def test_many_sessions_stand_without_a_spread_of_days():
    def rule(sessions, days):
        return Memory(title="t", content="c", context={
            "consolidated_from": ["a"], "derivations": {"sessions": sessions, "days": days}})

    assert consolidate.derivation_rung(rule(3, 3)) == "tested"
    assert consolidate.derivation_rung(rule(4, 1)) is None
    assert consolidate.derivation_rung(rule(5, 1)) == "tested"
    assert consolidate.derivation_rung(Memory(title="t", content="c")) is None


def test_project_label_without_one_project_becomes_general(env, variants):
    got = consolidate.parse_rule(_rule(variants, scope="project"), variants)
    assert got["scope"] == "general"
