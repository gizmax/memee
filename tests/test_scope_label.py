"""`memee scope label`: the local LLM labels old memories project/general.

No real LLM: ``scope_label.call_llm`` is monkeypatched.
"""

from __future__ import annotations

import json

import pytest

from memee.engine import scope_label
from memee.engine.scope import SCOPE_CROSS, SCOPE_PROJECT, scope_label as read_label
from memee.storage.models import AuditEvent, Memory, Project, ProjectMemory


def _mem(session, title, *, context=None, link=None, tags=("misc",)):
    m = Memory(type="lesson", title=title,
               content=f"{title}. WHY: it bit us once. WHEN: every time.",
               tags=list(tags), context=context)
    session.add(m)
    session.flush()
    if link is not None:
        session.add(ProjectMemory(project_id=link.id, memory_id=m.id))
    session.commit()
    return m


@pytest.fixture
def shelf(session, org):
    p = Project(organization_id=org.id, name="ShelfApp", path="/repos/shelfapp")
    session.add(p)
    session.commit()
    return p


def _reply(pairs):
    return json.dumps({"labels": [
        {"id": m.id[:8], "scope": s, "project": proj} for m, s, proj in pairs
    ]})


def test_dry_run_writes_nothing(session, shelf, monkeypatch):
    a = _mem(session, "Toolbar stretches on the phone grid")
    monkeypatch.setattr(scope_label, "call_llm",
                        lambda msgs, **kw: _reply([(a, "project", "ShelfApp")]))
    rep = scope_label.label_scopes(session)
    assert (rep.candidates, rep.labelled_project, rep.applied) == (1, 1, False)
    session.expire_all()
    assert read_label(session.get(Memory, a.id)) is None
    assert session.query(ProjectMemory).count() == 0
    assert session.query(AuditEvent).filter_by(action="scope_label").count() == 0


def test_apply_labels_links_and_audits(session, shelf, monkeypatch):
    a = _mem(session, "Toolbar stretches on the phone grid")
    b = _mem(session, "Dry-run every bulk operation first")
    c = _mem(session, "Reserved ids stay out of the removed set", link=shelf)
    d = _mem(session, "Unknown product detail about the tide table")
    seen = {}

    def fake(msgs, **kw):
        seen["user"] = msgs[1]["content"]
        return _reply([(a, "project", "shelfapp"), (b, "general", None),
                       (c, "project", None), (d, "project", "NoSuchProject")])

    monkeypatch.setattr(scope_label, "call_llm", fake)
    rep = scope_label.label_scopes(session, apply=True)
    assert "ShelfApp" in seen["user"]
    assert (rep.labelled_project, rep.labelled_general, rep.linked) == (3, 1, 1)
    session.expire_all()
    got = {k: session.get(Memory, m.id) for k, m in dict(a=a, b=b, c=c, d=d).items()}
    assert read_label(got["a"]) == SCOPE_PROJECT
    assert read_label(got["b"]) == SCOPE_CROSS
    assert got["a"].context["applies_to_by"] == "scope_label"
    assert [pm.project_id for pm in got["a"].projects] == [shelf.id]  # name matched
    assert got["d"].projects == []                                    # unknown name: no link
    assert session.query(AuditEvent).filter_by(action="scope_label").count() == 4
    # Idempotent: nothing left to ask.
    monkeypatch.setattr(scope_label, "call_llm",
                        lambda *a, **k: pytest.fail("no unlabelled memory left"))
    assert scope_label.label_scopes(session, apply=True).candidates == 0


def test_already_labelled_and_bad_replies_are_left_alone(session, shelf, monkeypatch):
    kept = _mem(session, "Labelled at intake already", context={"applies_to": "general"})
    a = _mem(session, "First unlabelled note about caching")
    b = _mem(session, "Second unlabelled note about caching")
    replies = iter([
        "sorry, I cannot do that",
        json.dumps({"labels": [{"id": "deadbeef", "scope": "general"},
                               {"id": b.id[:8], "scope": "everywhere"}]}),
    ])
    monkeypatch.setattr(scope_label, "call_llm", lambda msgs, **kw: next(replies))
    rep = scope_label.label_scopes(session, apply=True, batch_size=1)
    assert rep.candidates == 2 and rep.unparsed_batches == 1
    assert rep.labelled_project == rep.labelled_general == 0
    session.expire_all()
    assert read_label(session.get(Memory, a.id)) is None
    assert read_label(session.get(Memory, b.id)) is None
    assert session.get(Memory, kept.id).context == {"applies_to": "general"}


def test_endpoint_failure_skips_the_batch(session, monkeypatch):
    _mem(session, "A note the endpoint never answers for")

    def boom(msgs, **kw):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(scope_label, "call_llm", boom)
    rep = scope_label.label_scopes(session, apply=True)
    assert rep.failed_batches == 1 and rep.asked == 0


def test_unlinked_project_memory_is_silent_per_prompt(session, org, tmp_path):
    from memee.engine.router import smart_briefing

    for key, ctx in (("labelled", {"applies_to": "project"}), ("plain", None)):
        session.add(Memory(
            type="pattern", title=f"Retry queue backoff tuning {key}",
            content="Retry queue backoff tuning: cap the backoff at sixty seconds. "
                    "WHEN: any worker that retries against a rate-limited API.",
            tags=["queueing"], maturity="tested", confidence_score=0.7, context=ctx,
        ))
    session.commit()
    kw = dict(task="retry queue backoff tuning", token_budget=400, use_vectors=False)
    hook = smart_briefing(session, str(tmp_path / "home-repo"), per_prompt=True, **kw)
    assert "tuning plain" in hook and "tuning labelled" not in hook, hook
    explicit = smart_briefing(session, str(tmp_path / "home-repo"), **kw)
    assert "tuning labelled" in explicit, explicit


def test_unattended_pass_needs_a_live_endpoint_and_respects_the_cap(session, monkeypatch):
    notes = [_mem(session, f"Unlabelled note number {i} about retries") for i in range(3)]
    monkeypatch.setattr(scope_label, "live_endpoint", lambda: None)
    monkeypatch.setattr(scope_label, "call_llm", lambda *a, **k: pytest.fail("endpoint is down"))
    assert scope_label.label_if_alive(session) == {"endpoint_down": True, "labelled": 0}

    monkeypatch.setattr(scope_label, "live_endpoint", lambda: object())
    monkeypatch.setenv("MEMEE_SCOPE_LABEL_MAX_PER_RUN", "2")
    monkeypatch.setattr(
        scope_label, "call_llm",
        lambda msgs, **kw: _reply([(m, "general", None) for m in notes]),
    )
    out = scope_label.label_if_alive(session)
    assert out["labelled"] == 2 and out["general"] == 2
    assert len(scope_label.candidates(session)) == 1
