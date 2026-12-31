"""Forgetting, project-scoped profile, cross-project merges, read-only doctor."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from click.testing import CliRunner

from memee.engine.lifecycle import aged_out_memories, restore_memory, run_aging_cycle
from memee.engine.profile import general_facts, project_block, set_fact
from memee.hooks_config import merge_hooks
from memee.storage.models import Memory, Project, ProjectMemory, utcnow
from memee.storage.projects import merge_crosses_projects, same_family


def _mem(session, title, type="lesson", age=70, **kw):
    m = Memory(type=type, title=title, content=f"{title} because it matters", **kw)
    m.created_at = utcnow() - timedelta(days=age)
    session.add(m)
    session.flush()
    return m


def _project(session, org, name):
    p = Project(name=name, path=f"/work/{name}", organization_id=org.id)
    session.add(p)
    session.flush()
    return p


def _link(session, memory, project):
    session.add(ProjectMemory(project_id=project.id, memory_id=memory.id))
    session.flush()
    session.refresh(memory)


@pytest.mark.parametrize("age", [70, 400])
def test_age_never_retires_a_decision_or_a_human_note(session, age):
    kept = [
        _mem(session, "Use Postgres for billing", "decision", age),
        _mem(session, "Written by a person here", age=age, source_type="human"),
        _mem(session, "Pinned policy for everyone", age=age, is_authoritative=True),
        _mem(session, "Variant folded into a rule", age=age,
             context={"consolidated_into": "x"}),
    ]
    gone = _mem(session, "Unused observation nobody read", "observation", age)
    run_aging_cycle(session)
    assert all(m.maturity != "deprecated" for m in kept)
    assert gone.maturity == "deprecated"


def test_archive_can_be_switched_off(session, monkeypatch):
    # The object the engine holds: some files reload memee.config, and then a
    # fresh import here would patch a different one.
    from memee.engine.lifecycle import settings

    monkeypatch.setattr(settings, "archive_unused_days", 0)
    m = _mem(session, "Unused observation nobody read", "observation", 70)
    run_aging_cycle(session)
    assert m.maturity == "hypothesis"


def test_restore_brings_back_only_what_age_retired(session):
    aged = _mem(session, "Old decision retired by age", "decision")
    judged = _mem(session, "Decision someone withdrew", "decision")
    for m, why in ((aged, "Auto-archived: never used"), (judged, "Deprecated via x")):
        m.maturity, m.deprecated_at, m.deprecated_reason = "deprecated", utcnow(), why
    session.flush()
    rows = aged_out_memories(session, memory_type="decision")
    assert [m.id for m in rows] == [aged.id]
    restore_memory(session, aged)
    run_aging_cycle(session)
    assert aged.maturity == "hypothesis" and aged.deprecated_reason is None
    assert judged.maturity == "deprecated"


def test_family_and_cross_project_merge(session, org):
    assert same_family("SilentUboat", "SilentUboat-0.4.9")
    assert not same_family("Orbita", "TILEDUO") and not same_family("BF", "BF6")
    a, b = _project(session, org, "Orbita"), _project(session, org, "TILEDUO")
    b2 = _project(session, org, "TILEDUO-next")
    m1, m2, m3 = (_mem(session, f"Trial is local number {i}") for i in range(3))
    assert not merge_crosses_projects(m1, m2)
    _link(session, m1, a), _link(session, m2, b), _link(session, m3, b2)
    assert merge_crosses_projects(m1, m2)
    assert not merge_crosses_projects(m2, m3)
    m1.context = m2.context = {"applies_to": "general"}
    assert not merge_crosses_projects(m1, m2)


def test_profile_fact_is_scoped_to_its_project(session, org, monkeypatch):
    monkeypatch.setattr("memee.engine.embeddings.embed_document", lambda *_: None)
    _project(session, org, "Orbita")
    voice = set_fact(session, "orbita_voice", "Wants a real child voice in Polish")
    assert voice.project == "Orbita"
    set_fact(session, "typography", "Loves heavy Helvetica everywhere")
    named = set_fact(session, "map_look", "Between SimCity and OpenTTD",
                     project="TransportManager")
    assert [f.topic for f in general_facts(session)] == ["typography"]
    assert "orbita_voice" in project_block(session, "/work/Orbita-tvOS")
    assert project_block(session, "/work/Other") == ""
    set_fact(session, "map_look", "Between SimCity and OpenTTD", project="")
    assert named.project is None

    from memee.engine.persona import build_persona

    assert "orbita_voice" not in build_persona(session)
    assert "typography" in build_persona(session)


def test_rewriting_hooks_keeps_the_users_env_prefix():
    cmd = "MEMEE_LEARN_EXCLUDE_PATHS='~/.a b' /x/bin/memee learn --transcript-stdin"
    cfg = {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": cmd}]}]}}
    for _ in range(2):
        merge_hooks(cfg)
    entries = [h for b in cfg["hooks"]["SessionEnd"] for h in b["hooks"]]
    assert len(entries) == 1
    assert entries[0]["command"].startswith("MEMEE_LEARN_EXCLUDE_PATHS='~/.a b' ")


def test_plain_doctor_writes_nothing(tmp_path, monkeypatch):
    from memee.cli import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"model": "x"}))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = CliRunner().invoke(cli, ["doctor", "--ignore-multi-install"])
    assert result.exit_code == 0, result.output
    after = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert {p: b for p, b in after.items() if p in before} == before
    assert not [p for p in after if p.name.startswith("settings.json.bak")]


def test_accents_do_not_split_a_project_family():
    from memee.storage.projects import same_family

    assert same_family("Zastavky", "Zastávky!")
    assert not same_family("Orbita", "TILEDUO")
