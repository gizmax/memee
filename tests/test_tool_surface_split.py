"""v2.4.19 (plan 1.7) — core vs. admin MCP tool surface.

A default session lists the fourteen tools an agent uses inside a task
(eleven at v2.4.19, plus the three ``context_*`` tools that arrived with
the context store in v2.4.20).
The nine maintenance tools (nightly consolidation, cross-project pushes,
confidence bookkeeping, CMAM export) register only under
``MEMEE_MCP_ADMIN=1``. Registration is decided at import time, so these
tests reload the module under each environment and restore the default
afterwards.
"""

from __future__ import annotations

import asyncio
import importlib

import pytest

import memee.mcp_server as ms

CORE_TOOLS = {
    "memory_record",
    "memory_search",
    "memory_get",
    "search_feedback",
    "memory_suggest",
    "decision_record",
    "antipattern_record",
    "antipattern_check",
    "review_code",
    "get_briefing",
    "post_task_feedback",
    "context_write",
    "context_read",
    "context_list",
    # F2 personal layer
    "episode_record",
    "timeline_read",
    "profile_set",
    "profile_get",
    # proactive loop: the daily question + staging review (mobile connector)
    "interview",
    "stage_list",
    "stage_decide",
}


def _tool_names(module) -> set[str]:
    return {t.name for t in asyncio.run(module.mcp.list_tools())}


def _tools(module) -> dict[str, str]:
    return {t.name: (t.description or "") for t in asyncio.run(module.mcp.list_tools())}


@pytest.fixture
def reloaded(monkeypatch):
    """Reload mcp_server under a chosen MEMEE_MCP_ADMIN value.

    The module is reloaded once more on teardown with the ambient
    environment restored, so later tests see the default surface.
    """
    def _load(admin: str | None):
        if admin is None:
            monkeypatch.delenv(ms.ADMIN_ENV, raising=False)
        else:
            monkeypatch.setenv(ms.ADMIN_ENV, admin)
        return importlib.reload(ms)

    yield _load

    monkeypatch.undo()
    importlib.reload(ms)


def test_default_surface_is_core_only(reloaded):
    module = reloaded(None)
    assert _tool_names(module) == CORE_TOOLS
    assert not _tool_names(module) & module.ADMIN_TOOLS


def test_admin_env_adds_the_maintenance_tools(reloaded):
    module = reloaded("1")
    names = _tool_names(module)
    assert names == CORE_TOOLS | module.ADMIN_TOOLS
    assert len(names) == 30


@pytest.mark.parametrize("value", ["true", "yes", "on", "1"])
def test_admin_env_accepts_common_truthy_values(reloaded, value):
    assert reloaded(value).ADMIN_TOOLS <= _tool_names(reloaded(value))


@pytest.mark.parametrize("value", ["0", "", "false", "no", "off"])
def test_admin_env_falsy_values_keep_the_core_surface(reloaded, value):
    assert _tool_names(reloaded(value)) == CORE_TOOLS


def test_admin_functions_stay_callable_when_unregistered(reloaded):
    """Hiding a tool from the MCP list must not remove the Python function.

    The CLI, the dream job, and the tests all call these directly.
    """
    module = reloaded(None)
    for name in module.ADMIN_TOOLS:
        assert callable(getattr(module, name)), name


def test_core_tool_descriptions_open_with_a_call_when_line(reloaded):
    """Every listed tool states when to reach for it in its first line."""
    descriptions = _tools(reloaded(None))
    assert set(descriptions) == CORE_TOOLS
    offenders = [
        name for name, text in descriptions.items()
        if not text.strip().startswith("Call when") and not text.strip().startswith("Call at")
    ]
    assert not offenders, f"tools without a 'Call when …' opener: {offenders}"


def test_core_tool_descriptions_are_one_sentence_then_detail(reloaded):
    """The opener is a single sentence, and detail follows below it."""
    for name, text in _tools(reloaded(None)).items():
        first = text.strip().splitlines()[0]
        assert first.endswith("."), f"{name}: opener is not one sentence: {first!r}"
        assert len(first) < 120, f"{name}: opener too long: {first!r}"
        assert len(text.strip().splitlines()) > 1, f"{name}: opener with no detail"


def test_server_instructions_state_the_protocol(reloaded):
    instructions = reloaded(None).mcp.instructions or ""
    assert "get_briefing" in instructions
    assert "memory_record" in instructions
    assert "antipattern_check" in instructions


def test_admin_inventory_matches_the_registered_difference(reloaded):
    """ADMIN_TOOLS is the documented list, not a stale constant."""
    module = reloaded("1")
    assert _tool_names(module) - CORE_TOOLS == module.ADMIN_TOOLS
