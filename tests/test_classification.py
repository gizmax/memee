"""Write-time realm/sensitivity classification is CENTRAL (storage/classification).

The regression that motivated it: classification lived in ``plugins.on_record``,
called from only 3 of ~8 write paths, so a personal memory recorded through the
REST API or minted automatically by the SessionEnd transcript miner silently
persisted as shareable ``professional`` and leaked to every other agent.

These tests assert the guarantee holds at the door nobody remembers to
instrument: any ``Memory`` put in ``session.new`` is classified before flush,
regardless of how it was constructed.
"""

from __future__ import annotations


from memee.storage.models import Memory

PERSONAL = ("My wife Ada and I live at 42 Baker Street; this is our private "
            "home address and family detail.")
PROFESSIONAL = ("Always set a timeout on outbound HTTP calls, otherwise a hung "
                "dependency exhausts the connection pool during an incident.")


def _raw_memory(session, content, title, **kw):
    """Create a Memory the 'dumb' way — no on_record, like the REST route and
    the transcript miner do — and flush it."""
    m = Memory(type="observation", title=title, content=content,
               tags=["note"], source_agent="rest", **kw)
    session.add(m)
    session.commit()
    session.refresh(m)
    return m


def test_uninstrumented_write_classifies_personal(session):
    m = _raw_memory(session, PERSONAL, "Home and family note")
    assert m.realm == "personal", "personal content must not persist as shareable"


def test_uninstrumented_write_classifies_professional(session):
    m = _raw_memory(session, PROFESSIONAL, "HTTP timeout rule")
    assert m.realm == "professional"


def test_explicit_realm_is_respected(session):
    # Historical import sets realm explicitly — the listener must not override.
    m = _raw_memory(session, PERSONAL, "Deliberately professional", realm="professional")
    assert m.realm == "professional"


def test_sensitivity_is_classified_too(session):
    # Contact PII is elevated above the default 'internal' sharing tier by the
    # central path (proves sensitivity, not just realm, is classified).
    m = _raw_memory(
        session,
        "Reach me on +420 777 123 456 or at ada.private@example.com anytime.",
        "Contact details",
    )
    assert m.sensitivity != "internal"


def test_transcript_miner_classifies_personal(session, tmp_path):
    """The automated leak: the SessionEnd miner runs over raw conversation with
    no human choosing a realm."""
    import json

    from memee.engine.transcript import learn_from_transcript

    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({
        "type": "user",
        "message": {"role": "user",
                    "content": "remember this: my wife Ada and I are moving "
                               "house to a new home next month"},
    }) + "\n", encoding="utf-8")
    learn_from_transcript(session, str(path))
    m = session.query(Memory).order_by(Memory.created_at.desc()).first()
    assert m is not None and m.realm == "personal"


def test_dream_split_children_inherit_parent_privacy(session, monkeypatch):
    monkeypatch.setenv("MEMEE_MAX_CONTENT_BYTES", "200")
    from memee.engine.dream import _split_oversized_memories
    from memee.storage.models import MemoryConnection

    body = ("# Section one\n" + ("alpha " * 40) + "\n\n# Section two\n"
            + ("beta " * 40) + "\n\n# Section three\n" + ("gamma " * 40))
    parent = Memory(type="observation", title="A large personal bio",
                    content=body, tags=["bio"], realm="personal",
                    sensitivity="confidential")
    session.add(parent)
    session.commit()

    _split_oversized_memories(session)
    session.commit()

    children = (
        session.query(Memory)
        .join(MemoryConnection, MemoryConnection.target_id == Memory.id)
        .filter(MemoryConnection.source_id == parent.id,
                MemoryConnection.relationship_type == "part_of")
        .all()
    )
    assert children, "split should have produced children"
    for c in children:
        assert c.realm == "personal"
        assert c.sensitivity == "confidential"


def test_classifier_failure_is_fail_closed(session, monkeypatch):
    """A classifier bug must NOT persist a memory as the shareable defaults
    (professional/internal) — that would be a silent leak. When classify_memory
    raises, the memory is stamped with the most private realm/sensitivity so the
    router withholds it until a human re-classifies."""
    import memee.plugins as plugins

    def boom(_m):
        raise RuntimeError("classifier exploded")

    monkeypatch.setattr(plugins, "classify_memory", boom)
    m = _raw_memory(session, PROFESSIONAL, "A memory the classifier chokes on")
    assert m.realm == "personal", "fail-open leak: unclassified stored as shareable"
    assert m.sensitivity == "confidential"


def test_kill_switch_disables_autoclassify(session, monkeypatch):
    monkeypatch.setenv("MEMEE_AUTOCLASSIFY", "0")
    m = _raw_memory(session, PERSONAL, "Home note with switch off")
    # With the listener off and no on_record, the column default stands.
    assert m.realm == "professional"


# ── F4: Pro personal-realm-OFF enforcement across write paths ───────────────


def test_f4_transcript_miner_refuses_personal_on_pro_brain(session, tmp_path, monkeypatch):
    """The automatic SessionEnd miner must not land a personal fact on a Pro
    brain whose policy forbids the personal realm."""
    import json

    monkeypatch.setenv("MEMEE_EDITION", "pro")
    from memee.engine.transcript import learn_from_transcript

    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({
        "type": "user",
        "message": {"role": "user",
                    "content": "remember this: my wife Ada and I live at 42 "
                               "Baker Street, our private home"},
    }) + "\n", encoding="utf-8")
    report = learn_from_transcript(session, path)
    assert report["recorded"] == 0
    assert not session.query(Memory).filter(Memory.realm == "personal").count()


def test_f4_professional_still_stored_on_pro_brain(session, tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("MEMEE_EDITION", "pro")
    from memee.engine.transcript import learn_from_transcript

    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({
        "type": "user",
        "message": {"role": "user",
                    "content": "remember this: always set a timeout on outbound "
                               "HTTP calls to avoid a hung worker pool"},
    }) + "\n", encoding="utf-8")
    report = learn_from_transcript(session, path)
    assert report["recorded"] == 1
    assert session.query(Memory).filter(Memory.realm == "professional").count() == 1


def test_f4_personal_edition_keeps_personal(session, tmp_path, monkeypatch):
    """The whole enforcement is Pro-only — the personal edition is unchanged."""
    import json

    monkeypatch.delenv("MEMEE_EDITION", raising=False)
    from memee.engine.transcript import learn_from_transcript

    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({
        "type": "user",
        "message": {"role": "user",
                    "content": "remember this: my wife Ada and I live at home"},
    }) + "\n", encoding="utf-8")
    report = learn_from_transcript(session, path)
    assert report["recorded"] == 1
    assert session.query(Memory).filter(Memory.realm == "personal").count() == 1
