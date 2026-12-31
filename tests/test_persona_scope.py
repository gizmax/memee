"""Persona "How they work": principles only where they apply.

Global persona: only memories that apply across projects (not linked solely
to one project, not tagged or titled with a registered project's name, not
labelled project-specific). Per-project persona: those plus the project's
own. Tested-and-above, most established first, capped; one line when nothing
qualifies.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from memee.agent_instructions import persona_is_empty
from memee.engine.persona import build_persona
from memee.engine.profile import set_fact
from memee.engine.scope import (
    SCOPE_CROSS,
    SCOPE_PROJECT,
    memory_scope,
    registered_project_names,
    scope_label,
)
from memee.storage.models import (
    MaturityLevel,
    Memory,
    MemoryType,
    Project,
    ProjectMemory,
)

TESTED = MaturityLevel.TESTED.value


@pytest.fixture
def projects(session, org):
    shelf = Project(organization_id=org.id, name="ShelfApp", path="/repos/shelfapp")
    other = Project(organization_id=org.id, name="Harbor Game", path="/repos/harbor")
    session.add_all([shelf, other])
    session.commit()
    set_fact(session, "name", "Alex Example", pinned=True)
    return shelf, other


def _p(session, title, *, tags=("general",), maturity=TESTED, link=(), conf=0.6,
       mtype=MemoryType.DECISION.value):
    m = Memory(type=mtype, title=title, content=f"{title} because it held up.",
               tags=list(tags), maturity=maturity, confidence_score=conf)
    session.add(m)
    session.flush()
    for p in link:
        session.add(ProjectMemory(project_id=p.id, memory_id=m.id))
    session.commit()
    return m


def _work(doc: str) -> str:
    return doc.split("## How they work", 1)[1].split("\n## ", 1)[0]


def _bullets(doc: str) -> list[str]:
    return [ln for ln in _work(doc).splitlines() if ln.startswith("- ")]


# ── structural scope ──────────────────────────────────────────────────────


def test_global_keeps_cross_project_and_drops_project_scoped(session, projects):
    shelf, other = projects
    _p(session, "Dry-run every bulk operation before applying it")
    _p(session, "ShelfApp reserved ids stay out of the removed set")       # title
    _p(session, "Keep the enum exhaustive", tags=["shelfapp", "kotlin"])  # tag
    _p(session, "Harbor Game rain falls only from clouds")               # 2-word name
    _p(session, "Snap screenshots after the frame is drawn", link=[shelf])  # 1 link
    _p(session, "Write the failing test before the fix", link=[shelf, other])
    doc = build_persona(session)
    work = _work(doc)
    assert "Dry-run every bulk operation" in work
    assert "Write the failing test before the fix" in work
    for gone in ("reserved ids", "exhaustive", "rain falls", "Snap screenshots"):
        assert gone not in work, gone


def test_per_project_persona_adds_its_own_and_keeps_others_out(session, projects):
    shelf, other = projects
    _p(session, "Dry-run every bulk operation before applying it")
    _p(session, "ShelfApp reserved ids stay out of the removed set")
    _p(session, "Snap screenshots after the frame is drawn", link=[shelf])
    _p(session, "Harbor Game rain falls only from clouds", link=[other])
    work = _work(build_persona(session, project_path=shelf.path))
    assert "Dry-run every bulk operation" in work
    assert "reserved ids" in work
    assert "Snap screenshots" in work
    assert "rain falls" not in work
    assert "or to this project (ShelfApp)" in work


def test_validated_does_not_override_scope(session, projects):
    shelf, _ = projects
    _p(session, "Snap screenshots after the frame is drawn", link=[shelf],
       maturity=MaturityLevel.VALIDATED.value, conf=0.9)
    assert "Snap screenshots" not in _work(build_persona(session))


# ── explicit scope label ──────────────────────────────────────────────────


def test_label_project_wins_over_generic_wording(session, projects):
    _p(session, "Dry-run every bulk operation before applying it",
       tags=["ops", "scope:project"])
    assert "Dry-run" not in _work(build_persona(session))


def test_label_cross_overrides_a_lone_link(session, projects):
    shelf, _ = projects
    _p(session, "Re-read the file before retrying a failed edit",
       tags=["tools", "scope:cross-project"], link=[shelf])
    assert "Re-read the file" in _work(build_persona(session))


def test_label_cross_cannot_contradict_a_title_naming_a_project(session, projects):
    _p(session, "ShelfApp reserved ids stay out of the removed set",
       tags=["scope:cross-project"])
    assert "reserved ids" not in _work(build_persona(session))


def test_scope_attribute_is_read_when_the_model_has_one(session, projects):
    names = registered_project_names(session)
    obj = SimpleNamespace(scope="project-specific", tags=[], title="Generic", projects=[])
    assert scope_label(obj) == SCOPE_PROJECT
    assert memory_scope(obj, names) == SCOPE_PROJECT
    obj = SimpleNamespace(scope="cross-project", tags=[], title="Generic",
                          projects=[SimpleNamespace(project_id="x")])
    assert memory_scope(obj, names) == SCOPE_CROSS
    obj = SimpleNamespace(tags=[], title="Generic", projects=[])
    assert scope_label(obj) is None
    assert memory_scope(obj, names) == SCOPE_CROSS


# ── maturity, cap, empty ──────────────────────────────────────────────────


def test_hypotheses_are_not_principles_by_default(session, projects):
    _p(session, "Dry-run every bulk operation before applying it",
       maturity=MaturityLevel.HYPOTHESIS.value, conf=0.99)
    doc = build_persona(session)
    assert "Dry-run" not in doc
    assert "_No operating principles that apply across their projects have " \
           "been tested in practice yet._" in doc
    assert persona_is_empty(doc) is False   # the profile still says something


def test_empty_principles_alone_is_an_empty_persona(session):
    session.add(Memory(
        type=MemoryType.DECISION.value, title="A hunch that is not yet tested",
        content="nothing behind it yet at all", tags=["x"],
        maturity=MaturityLevel.HYPOTHESIS.value,
    ))
    session.commit()
    doc = build_persona(session)
    assert "## How they work" in doc
    assert persona_is_empty(doc) is True


def test_established_first_and_header_says_what_is_listed(session, projects):
    _p(session, "Tested rule with a high confidence score", conf=0.95)
    _p(session, "Validated rule with a lower confidence score",
       maturity=MaturityLevel.VALIDATED.value, conf=0.75)
    work = _work(build_persona(session))
    assert work.index("Validated rule") < work.index("Tested rule")
    assert "1 established (validated or canon), 1 tested in practice" in work


def test_all_established_header_has_no_caveat(session, projects):
    _p(session, "Validated rule about release notes",
       maturity=MaturityLevel.VALIDATED.value, conf=0.8)
    work = _work(build_persona(session))
    assert "apply across their projects:" in work
    assert "not yet established" not in work


def test_item_cap(session, projects, monkeypatch):
    for i in range(20):
        _p(session, f"Cross-project rule number {i} about careful releases")
    monkeypatch.setenv("MEMEE_PERSONA_PRINCIPLES_MAX", "5")
    assert len(_bullets(build_persona(session))) == 5


def test_token_cap(session, projects, monkeypatch):
    from memee.engine.router import _count_tokens

    for i in range(20):
        _p(session, f"Cross-project rule number {i} about careful releases")
    monkeypatch.setenv("MEMEE_PERSONA_PRINCIPLES_TOKENS", "80")
    bullets = _bullets(build_persona(session))
    assert bullets and _count_tokens("\n".join(bullets)) <= 80


def test_task_routed_principles_are_scoped_too(session, projects):
    shelf, _ = projects
    _p(session, "Releases: dry-run every bulk migration before applying it",
       tags=["releases"])
    _p(session, "Releases of ShelfApp ship on Tuesdays", tags=["releases"])
    work = _work(build_persona(session, task="plan the releases"))
    assert "dry-run every bulk migration" in work
    assert "Tuesdays" not in work


def test_scope_label_reads_session_learning_context():
    from types import SimpleNamespace

    from memee.engine.scope import SCOPE_CROSS, SCOPE_PROJECT, scope_label

    assert scope_label(SimpleNamespace(tags=[], context={"applies_to": "project"})) == SCOPE_PROJECT
    assert scope_label(SimpleNamespace(tags=[], context={"applies_to": "general"})) == SCOPE_CROSS
    # imported rows carry a plain string there
    assert scope_label(SimpleNamespace(tags=[], context="free text")) is None
