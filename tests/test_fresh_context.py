"""A pass that waits for a model must not undo what was written meanwhile."""

from sqlalchemy import update

from memee.engine import gloss, scope_label
from memee.storage.models import Memory


def _note(session):
    m = Memory(type="lesson", title="Retry queue calls with jitter",
               content="Retries need jitter because clients overload the queue.", tags=["queue"])
    session.add(m)
    session.commit()
    return m


def _meanwhile(session, m):
    """Another process writes while the model thinks."""
    session.execute(update(Memory).where(Memory.id == m.id).values(
        context={"team_withdrawn": "s1"}).execution_options(synchronize_session=False))


def test_scope_label(session, monkeypatch):
    m = _note(session)

    def reply(*a, **k):
        _meanwhile(session, m)
        return "x"
    monkeypatch.setattr(scope_label, "call_llm", reply)
    monkeypatch.setattr(scope_label, "parse_labels",
                        lambda *a: {m.id: {"scope": "general", "project": None}})
    scope_label.label_scopes(session, apply=True)
    session.expire_all()
    assert m.context["team_withdrawn"] == "s1" and m.context["applies_to"] == "general"


def test_gloss(session, monkeypatch):
    m = _note(session)
    monkeypatch.setattr(gloss, "enabled", lambda: True)
    monkeypatch.setattr(gloss, "translate", lambda notes, **k: {notes[0]["id"]: "Opakovat s rozptylem"})
    orig = gloss.candidates

    def then_write(s, limit):
        rows = orig(s, limit)
        monkeypatch.setattr("memee.redaction.redact_secrets",
                            lambda t: (_meanwhile(session, m), t)[1])
        return rows
    monkeypatch.setattr(gloss, "candidates", then_write)
    gloss.write_glosses(session, apply=True, workers=1)
    session.expire_all()
    assert m.summary and m.context["team_withdrawn"] == "s1" and m.context["gloss"]
