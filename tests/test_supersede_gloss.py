"""A newer decision replaces an older one; glosses for search across languages."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from memee.engine import gloss, supersede
from memee.storage.models import Memory, Project, ProjectMemory

NOW = datetime.now(timezone.utc)


@pytest.fixture
def trial(session, org):
    """Two decisions of one project: two days, later seven days."""
    home = Project(organization_id=org.id, name="Orbita", path="/work/Orbita")
    old = Memory(type="decision", title="Trial lasts two days", content="Chose two days trial",
                 tags=["decision"], embedding=[1.0, 0.0], created_at=NOW - timedelta(days=9))
    new = Memory(type="decision", title="Trial lasts seven days", content="Chose seven days trial",
                 tags=["decision"], embedding=[0.99, 0.1], created_at=NOW)
    session.add_all([home, old, new])
    session.flush()
    session.add_all([ProjectMemory(project_id=home.id, memory_id=m.id) for m in (old, new)])
    session.commit()
    return old, new


def _titles(session, query="trial lasts days"):
    from memee.engine.search import search_memories

    return [r["memory"].title for r in search_memories(session, query, use_vectors=False)]


def test_replaced_decision_ranks_last_and_can_come_back(session, trial):
    old, new = trial
    assert supersede.mark(session, new, old)
    session.commit()
    assert supersede.out_of_circulation(old) and not supersede.out_of_circulation(new)
    assert _titles(session) == [new.title, old.title]
    assert not supersede.mark(session, new, old)  # already so
    assert not supersede.mark(session, old, new)  # a circle
    assert not supersede.mark(session, new, new)
    assert supersede.undo(session, old) and not supersede.out_of_circulation(old)


def test_model_only_asks_and_the_answer_settles_it(session, trial, monkeypatch):
    from memee.engine import interview

    old, new = trial
    monkeypatch.setattr(supersede, "call_llm", lambda *a, **k: json.dumps(
        {"replaced": "yes", "old_says": "two", "new_says": "seven"}))
    (row,) = supersede.scan(session, apply=True)
    assert row["replaced"] and not supersede.out_of_circulation(old)
    assert supersede.pairs(session) == []  # not judged twice
    q = interview.next_question(session)
    assert set(q["options"]) == {old.title, new.title}
    out = interview.answer(session, q["key"], new.title)
    assert out["status"] == "settled"
    assert supersede.superseded_by(old) == new.id


def test_similar_decisions_stay_within_the_project(session, org, trial):
    old, new = trial
    other = Memory(type="decision", title="Trial elsewhere", content="Another product",
                   tags=["decision"], embedding=[1.0, 0.0], created_at=NOW)
    session.add(other)
    session.commit()
    assert supersede.similar_older(session, new) == [old]


def test_recording_over_a_lookalike_replaces_instead_of_merging(session, org, monkeypatch):
    from memee import mcp_server as srv

    monkeypatch.setattr(srv, "_get_session", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)

    def record(**kw):
        return json.loads(asyncio.run(srv.decision_record(**kw)))

    first = record(chosen="2 days, because reviewers asked", title="Orbita trial length in days")
    old_id = first["decision"]["memory_id"]
    second = record(chosen="7 days, because reviewers asked",
                    title="Orbita trial length in days", replaces=old_id[:8])
    assert second["status"] == "recorded" and second["replaced"][0]["id"] == old_id
    assert supersede.superseded_by(session.get(Memory, old_id)) == second["decision"]["memory_id"]
    bad = record(chosen="blue, because it is calm", title="Icon colour for the winter build",
                 replaces="ffffffff")
    assert bad["not_replaced"] == ["ffffffff"]


# ── Glosses ──


@pytest.fixture
def langs(monkeypatch):
    monkeypatch.setenv("MEMEE_SEARCH_LANGUAGES", "Czech, English")


def _reply(notes, text, lang="English"):
    return json.dumps({"glosses": [
        {"id": n["id"], "written_in": "Czech", "gloss_in": lang, "text": text} for n in notes]})


def test_gloss_makes_a_note_findable_and_leaves_it_alone(session, org, langs, monkeypatch):
    m = Memory(type="decision", title="Srážky padají jen z mraků", tags=["x"],
               content="Déšť ani sníh nesmí padat z jasné oblohy")
    session.add(m)
    session.commit()
    before = m.updated_at
    monkeypatch.setattr(gloss, "call_llm", lambda msgs, **k: _reply(
        json.loads(msgs[1]["content"]), "Rain falls only from clouds, never a clear sky"))
    assert _titles(session, "can it rain from a clear sky") == []
    assert gloss.write_glosses(session, apply=True)["written"] == 1
    assert _titles(session, "can it rain from a clear sky") == [m.title]
    assert m.updated_at == before and gloss.candidates(session) == []
    m.content = "Déšť, sníh ani kroupy nesmí padat z jasné oblohy"
    session.commit()
    assert gloss.candidates(session) == [m]


def test_a_gloss_in_the_same_language_is_asked_for_again(langs, monkeypatch):
    note = {"id": "aaaaaaaa", "title": "Apache kills the parent test script",
            "text": "It signals the whole process group on shutdown"}
    asked = []

    def llm(msgs, **k):
        asked.append(msgs[0]["content"])
        return _reply([note], "Apache kills the parent test script on shutdown"
                      if len(asked) == 1 else "Apache při vypnutí zabije i nadřazený skript")

    monkeypatch.setattr(gloss, "call_llm", llm)
    assert gloss.translate([note]) == {"aaaaaaaa": "Apache při vypnutí zabije i nadřazený skript"}
    assert "write every gloss in Czech" in asked[1]


def test_a_hopeless_note_is_not_asked_about_every_half_hour(session, org, langs, monkeypatch):
    m = Memory(type="decision", title="Icon colour is blue", content="Because it is calm",
               tags=["x"])
    session.add(m)
    session.commit()

    def down(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(gloss, "call_llm", down)
    assert gloss.write_glosses(session, apply=True)["failed_batches"] == 1
    assert gloss.candidates(session) == [m]  # a dead server is not the note's fault
    monkeypatch.setattr(gloss, "call_llm", lambda *a, **k: "no idea")
    assert gloss.write_glosses(session, apply=True)["written"] == 0
    assert gloss.candidates(session) == [] and m.summary is None


def test_gloss_is_off_without_languages(session, org, monkeypatch):
    monkeypatch.delenv("MEMEE_SEARCH_LANGUAGES", raising=False)
    assert gloss.write_glosses(session, apply=True)["candidates"] == 0
    assert gloss.dream_pass(session) == 0


def test_the_vector_is_the_mean_of_note_and_gloss(monkeypatch):
    from memee.engine import embeddings as emb

    monkeypatch.setattr(emb, "embed_document", lambda t: [0.0, 2.0] if t == "gloss" else [1.0, 0.0])
    assert emb.embed_memory_text("t", "c") == [1.0, 0.0]
    assert emb.embed_memory_text("t", "c", gloss="gloss") == pytest.approx([0.7071, 0.7071], abs=1e-3)


def test_a_gloss_is_never_shown_as_the_note():
    from memee.engine.router import _snippet

    m = Memory(title="Zkouška trvá sedm dní", content="Dva dny byly na rodiny málo.",
               summary="The trial lasts seven days", context={"gloss": "abc"})
    assert "Dva dny" in _snippet(m)
    m.context = {}
    assert "seven days" in _snippet(m)
