"""Notes a newer one changed carry the correction; the proof report counts use."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from memee.engine import currency, proof
from memee.storage.audit import log_event
from memee.storage.models import Memory, Project, ProjectMemory, SearchEvent

NOW = datetime.now(timezone.utc)


def _note(title, content, days, vec, **kw):
    return Memory(type=kw.pop("type", "decision"), title=title, content=content, tags=["x"],
                  embedding=vec, created_at=NOW - timedelta(days=days), **kw)


@pytest.fixture
def notes(session, org):
    home = Project(organization_id=org.id, name="Atlas", path="/work/atlas")
    other = Project(organization_id=org.id, name="Borealis", path="/work/borealis")
    old = _note("Free tier has 24 countries", "Four per continent are free.", 40, [1.0, 0.0])
    new = _note("Free tier cut", "From 1.6 the free tier has 12 countries.", 5, [0.9, 0.43])
    far = _note("Borealis free tier", "Borealis has 3 free maps.", 1, [1.0, 0.0])
    session.add_all([home, other, old, new, far])
    session.flush()
    session.add_all([ProjectMemory(project_id=p.id, memory_id=m.id)
                     for p, m in ((home, old), (home, new), (other, far))])
    session.commit()
    return old, new, far


YES = json.dumps({"outdated": "yes", "by": 1, "old_says": "24 free countries",
                  "new_says": "12 free countries", "claim": "right"})


def test_a_claim_must_survive_a_second_look(session, notes, monkeypatch):
    old, *_ = notes
    monkeypatch.setattr(currency, "call_llm", lambda m, **k:
                        '{"claim": "wrong"}' if "CLAIM" in m[1]["content"] else YES)
    rep = currency.check(session, apply=True)
    assert (rep["checked"], rep["outdated"]) == (1, 0)
    session.refresh(old)
    assert currency.outdated(old) is None and currency.candidates(session) == []


def test_a_newer_note_of_the_same_project_corrects_the_older(session, notes, monkeypatch):
    old, new, far = notes
    asked = []
    monkeypatch.setattr(currency, "call_llm", lambda m, **k: asked.append(m[1]["content"]) or YES)
    before = old.updated_at
    assert currency.check(session)["outdated"] == 1 and currency.outdated(old) is None  # dry run
    rep = currency.check(session, apply=True)
    assert (rep["checked"], rep["outdated"], rep["failed"]) == (1, 1, 0)
    assert "Borealis" not in asked[0]
    session.refresh(old)
    mark = currency.outdated(old)
    assert mark["by"] == new.id and mark["now"] == "12 free countries"
    assert old.updated_at == before and old.content == "Four per continent are free."
    assert currency.candidates(session) == []


def test_everyone_who_reads_the_note_sees_the_correction(session, notes, monkeypatch):
    from memee.engine.citations import describe
    from memee.engine.router import _bullet
    from memee.engine.telemetry import routed_hashes
    from memee.gateway import _note_line
    from memee.mcp_server import _memory_to_dict

    old, new, _ = notes
    monkeypatch.setattr(currency, "call_llm", lambda *a, **k: YES)
    currency.check(session, apply=True)
    session.refresh(old)
    line = _bullet("✓", old)
    assert "says: 12 free countries" in line and f"mem:{new.id[:8]}" in line and "\n" not in line
    assert f"{old.created_at:%Y-%m-%d}" in line
    assert "12 free countries" not in _bullet("✓", old, current=False)
    assert "12 free countries" in _note_line(old)
    assert _memory_to_dict(old)["outdated"]["by"] == new.id
    assert describe(session, old)["outdated"]["said"] == "24 free countries"
    assert "outdated" not in _memory_to_dict(new)
    assert "⚠" not in _bullet("✓", new)
    assert new.id[:8] not in str(routed_hashes(line))


def test_a_note_is_compared_again_when_something_changed(session, notes, monkeypatch):
    old, new, _ = notes
    monkeypatch.setattr(currency, "call_llm", lambda *a, **k: YES)
    currency.check(session, apply=True)
    session.refresh(old)
    old.content = "Four per continent, for ever."
    session.commit()
    assert [o.id for o, _ in currency.candidates(session)] == [old.id]
    monkeypatch.setattr(currency, "call_llm", lambda *a, **k: '{"outdated": "no"}')
    currency.check(session, apply=True)
    session.refresh(old)
    assert currency.outdated(old) is None and currency.candidates(session) == []


def test_a_correction_dies_with_its_source(session, notes, monkeypatch):
    old, new, _ = notes
    monkeypatch.setattr(currency, "call_llm", lambda *a, **k: YES)
    currency.check(session, apply=True)
    new.deprecated_at = NOW
    session.commit()
    assert currency.drop_dead_marks(session) == 1
    session.refresh(old)
    assert currency.outdated(old) is None


def test_no_usable_answer_changes_nothing(session, notes, monkeypatch):
    assert currency.parse("what?", 2) is None
    assert currency.parse('{"outdated": "yes", "by": 3, "old_says": "a", "new_says": "b"}', 2) is None
    assert currency.parse('{"outdated": "yes", "by": 1, "old_says": "", "new_says": "b"}', 2) is None
    assert currency.parse('{"outdated": "no"}', 2) == {}

    def down(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(currency, "call_llm", down)
    assert currency.check(session, apply=True)["failed"] == 1
    assert len(currency.candidates(session)) == 1


def test_a_second_model_confirms_and_the_first_stands_in(session, notes, monkeypatch):
    from memee.config import settings

    monkeypatch.setattr(settings, "currency_confirm_base_url", "http://second/v1")
    monkeypatch.setattr(settings, "currency_confirm_model", "other")
    asked, down = [], []

    def llm(messages, *, endpoint=None, **k):
        asked.append(getattr(endpoint, "model", "first"))
        if endpoint is not None and down:
            raise OSError("down")
        return '{"claim": "wrong"}' if endpoint is not None else YES

    monkeypatch.setattr(currency, "call_llm", llm)
    assert currency.check(session)["outdated"] == 0 and asked == ["first", "other"]
    down.append(1)
    assert currency.check(session)["outdated"] == 1


def test_a_server_that_went_away_ends_the_run(session, notes, monkeypatch):
    calls = []

    def down(*a, **k):
        calls.append(1)
        raise OSError("down")

    old, new, _ = notes
    monkeypatch.setattr(currency, "call_llm", down)
    monkeypatch.setattr(currency, "candidates", lambda s, limit=0: [(old, [new])] * 40)
    currency.check(session, workers=1)
    assert len(calls) == currency.MAX_FAILURES


def _search(session, memory, agent, sid, when):
    e = SearchEvent(query_text="q", returned_count=3, latency_ms=1, top_memory_id=memory.id,
                    actor_agent=agent, session_id=sid, created_at=when, ranker_version="rrf_v1")
    session.add(e)
    session.commit()
    return e


def test_proof_counts_one_use_once_and_names_the_apps(session, notes):
    old, new, _ = notes
    old.source_agent, new.source_agent = "claude-code", "codex-mcp-client"
    for memory, agent, sid in ((old, "codex-mcp-client", "s1"), (old, "codex-mcp-client", "s1"),
                               (new, "session-learn", "s2"), (new, "codex-mcp-client", "s3")):
        log_event(session, "validate_cited", memory, actor_agent=agent, actor_session=sid)
    session.commit()
    # The search that had found it, marked by the citation: not a second use.
    e = _search(session, old, "claude-code", "s9", NOW - timedelta(hours=1))
    e.accepted_memory_id = old.id
    session.commit()
    rep = proof.report(session, since=NOW - timedelta(days=30))
    assert (rep["uses"], rep["notes_used"], rep["conversations_helped"]) == (3, 2, 3)
    assert {(c["from"], c["to"]): c["uses"] for c in rep["crossed"]} == {
        ("Claude", "Codex"): 1, ("Codex", "Claude"): 1}
    text = proof.render(rep)
    assert "2 notes used" in text and "Claude → Codex: 1×" in text
    empty = proof.report(session, since=NOW - timedelta(days=30), until=NOW - timedelta(days=20))
    assert "No note was provably used" in proof.render(empty)


def test_a_citation_credits_only_its_own_conversation(session, notes):
    from memee.engine.telemetry import reconcile_acceptance

    old, *_ = notes
    mine = _search(session, old, "codex-mcp-client", "mine", NOW - timedelta(hours=2))
    _search(session, old, "claude-code", "theirs", NOW - timedelta(hours=1))
    assert reconcile_acceptance(session, old.id, session_id="mine") == mine.id
    assert reconcile_acceptance(session, old.id, session_id="nobody") is None


def test_the_monthly_report_is_written_once(session, notes, tmp_path, monkeypatch):
    from memee.bar import briefs

    monkeypatch.setattr(briefs, "briefs_dir", lambda: tmp_path / "briefs")
    log_event(session, "validate_cited", notes[0], actor_session="s1").created_at = datetime(2026, 12, 9)
    session.commit()
    path = proof.monthly(session, now=datetime(2027, 1, 3, tzinfo=timezone.utc))
    assert path.name == "proof-202612.md" and "2026-12-01 – 2027-01-01" in path.read_text()
    assert proof.monthly(session, now=datetime(2027, 1, 9, tzinfo=timezone.utc)) is None


def test_a_month_without_anything_gets_no_report(session, tmp_path, monkeypatch):
    from memee.bar import briefs

    monkeypatch.setattr(briefs, "briefs_dir", lambda: tmp_path / "briefs")
    assert proof.monthly(session, now=datetime(2020, 1, 3, tzinfo=timezone.utc)) is None
    assert not list(tmp_path.glob("briefs/*"))
