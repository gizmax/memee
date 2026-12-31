"""Where a memory applies: one project, or across projects.

The router already answers a narrower question on every briefing — "is this
memory scoped to a project other than the one being briefed?"
(``router._is_foreign_memory``: project links, a tag naming a registered
project, a title n-gram naming one). This module asks the same thing without a
home project, and for a given home, by *calling* those helpers read-only, so
there is one definition of "this memory is that project's", not two.

Two consumers:

* the persona (``engine/persona.py``) keeps a global "How they work" section
  to memories that apply across projects, and a per-project persona to those
  plus the home project's own;
* the personal-edition maturity ladder (``engine/personal_ladder.py``) lets a
  project-scoped memory become ``validated`` for its project, but keeps
  ``canon`` for knowledge that is not one project's.

Scope label. Session-learning may label a memory's scope at intake. The label
is read from a ``scope`` attribute when the model has one, from
``Memory.context["applies_to"]`` (what the session-learning worker writes),
else from a ``scope:<value>`` tag; values ``project`` / ``project-specific`` mean
project-scoped, ``cross-project`` / ``cross`` / ``global`` / ``general`` mean
cross-project. A ``project`` label always wins. A ``cross-project`` label
overrides a lone project *link* (MCP writes link every memory to the cwd
project, so a link says where something was learned, not where it applies),
but not a tag or title that names a registered project — a label cannot
contradict the memory's own words. No label: the structural rules decide.
"""

from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy.orm import Session

SCOPE_PROJECT = "project"
SCOPE_CROSS = "cross_project"

_PROJECT_LABELS = frozenset({
    "project", "project-specific", "project_specific", "projectspecific",
    "local",
})
_CROSS_LABELS = frozenset({
    "cross", "cross-project", "cross_project", "crossproject",
    "global", "general",
})


def scope_label(memory) -> str | None:
    """The explicit scope label on ``memory``, normalised, or ``None``."""
    raw = getattr(memory, "scope", None)
    candidates: list[str] = []
    if isinstance(raw, str) and raw.strip():
        candidates.append(raw)
    # Session-learning stores its label in ``Memory.context`` as
    # ``{"applies_to": "project" | "general"}`` (``context`` is a plain
    # string on some imported rows -- ignored).
    ctx = getattr(memory, "context", None)
    if isinstance(ctx, dict):
        applies = ctx.get("applies_to")
        if isinstance(applies, str) and applies.strip():
            candidates.append(applies)
    for tag in getattr(memory, "tags", None) or []:
        t = str(tag).strip().lower()
        if t.startswith("scope:"):
            candidates.append(t.split(":", 1)[1])
    for value in candidates:
        v = value.strip().lower()
        if v in _PROJECT_LABELS:
            return SCOPE_PROJECT
        if v in _CROSS_LABELS:
            return SCOPE_CROSS
    return None


def registered_project_names(session: Session) -> set[str]:
    """Normalised names / path basenames of every registered project.

    ``router._other_project_names`` with no home: the same normalisation and
    the same 4-char floor, so a name the router treats as a project here is
    one too.
    """
    from memee.engine.router import _other_project_names

    try:
        return _other_project_names(session, None, None)
    except Exception:  # pragma: no cover - a scope read never breaks a caller
        return set()


def _names_a_project(memory, names: set[str]) -> bool:
    """A tag or title n-gram names a registered project (links ignored)."""
    if not names:
        return False
    from memee.engine.router import _is_foreign_memory

    unlinked = SimpleNamespace(
        projects=[], tags=getattr(memory, "tags", None) or [],
        title=getattr(memory, "title", "") or "",
    )
    # home_id None + no home vocabulary: "foreign" == "scoped to some
    # registered project" -- exactly the tag/title half of the router's test.
    return _is_foreign_memory(unlinked, None, names, set())


def _linked_ids(memory) -> set:
    return {pm.project_id for pm in (getattr(memory, "projects", None) or [])}


def memory_scope(memory, names: set[str]) -> str:
    """``SCOPE_PROJECT`` or ``SCOPE_CROSS`` for ``memory`` (no home).

    Project-scoped when it is labelled so, linked to exactly one project
    (unless labelled cross-project), or tagged / titled with a registered
    project's name. Everything else applies across projects.
    """
    label = scope_label(memory)
    if label == SCOPE_PROJECT:
        return SCOPE_PROJECT
    if _names_a_project(memory, names):
        return SCOPE_PROJECT
    if label == SCOPE_CROSS:
        return SCOPE_CROSS
    if len(_linked_ids(memory)) == 1:
        return SCOPE_PROJECT
    return SCOPE_CROSS


def belongs_to_home(
    session: Session,
    memory,
    *,
    home,
    project_path: str | None,
    home_vocab: set[str] | None = None,
) -> bool:
    """True when ``memory`` is the home project's own or plainly relevant to
    it: linked to it, named for it by tag/title, or sharing a tag with the
    home vocabulary (stack/tags, plus task words) — the exemption
    ``router.smart_briefing``'s stay-home rule grants, so a Godot lesson from
    another Godot game still reaches a Godot project."""
    from memee.engine.router import _norm_ident

    home_id = getattr(home, "id", None)
    if home_id is not None and home_id in _linked_ids(memory):
        return True
    keys: set[str] = set()
    if home is not None and getattr(home, "name", None):
        keys.add(_norm_ident(home.name))
    if project_path:
        from pathlib import Path

        keys.add(_norm_ident(Path(project_path).name))
    keys = {k for k in keys if len(k) >= 4}
    if keys and _names_a_project(memory, keys):
        return True
    tags = {str(t).lower() for t in (getattr(memory, "tags", None) or [])}
    return bool(tags & (home_vocab or set()))


def applies_here(
    session: Session,
    memory,
    *,
    names: set[str],
    home=None,
    project_path: str | None = None,
    home_vocab: set[str] | None = None,
) -> bool:
    """Should ``memory`` be listed for this audience?

    Global (no ``project_path``): only cross-project memories. For a project:
    the home project's own (``belongs_to_home``) plus cross-project ones;
    never another project's.
    """
    if not project_path:
        return memory_scope(memory, names) == SCOPE_CROSS
    if belongs_to_home(
        session, memory, home=home, project_path=project_path,
        home_vocab=home_vocab,
    ):
        return True
    # Not the home's own: listed only when it is nobody's in particular. A
    # memory scoped to another project is exactly what ``memory_scope``
    # reports as project-scoped (single link, or a tag/title naming it).
    return memory_scope(memory, names) == SCOPE_CROSS
