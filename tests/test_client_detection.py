"""Hook-less clients: who is calling, and are they calling at all?

Claude Desktop's ``initialize`` carries no usable ``clientInfo.name``, so its
reads landed in ``memee adoption`` as "unknown" and doctor said "configured"
while the model there had made zero tool calls in 30 days.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from memee import provenance


@pytest.fixture(autouse=True)
def _reset_cache():
    provenance._parent_label_cache = None
    yield
    provenance._parent_label_cache = None


@pytest.mark.parametrize("chain, label", [
    (["/Applications/Claude.app/Contents/Helpers/disclaimer",
      "/Applications/Claude.app/Contents/MacOS/Claude"], "claude-desktop"),
    (["/Applications/Cursor.app/Contents/MacOS/Cursor"], "cursor"),
    (["codex", "/bin/zsh"], "codex"),
    (["/Users/x/.local/bin/claude", "/bin/zsh"], "claude-code"),
    (["/bin/zsh", "/sbin/launchd"], ""),
    ([], ""),
])
def test_label_from_process_chain(chain, label):
    assert provenance.label_from_process_chain(chain) == label


def test_desktop_app_wins_over_bare_claude_basename():
    """``…/Claude.app/Contents/MacOS/Claude`` must never read as claude-code."""
    chain = ["/Applications/Claude.app/Contents/MacOS/Claude"]
    assert provenance.label_from_process_chain(chain) == "claude-desktop"


def test_mcp_client_info_falls_back_to_the_process_tree(monkeypatch):
    monkeypatch.setattr(provenance, "_process_chain",
                        lambda *a, **k: ["/Applications/Claude.app/Contents/Helpers/disclaimer"])
    ctx = SimpleNamespace(
        session=SimpleNamespace(client_params=SimpleNamespace(clientInfo=SimpleNamespace(name=""))),
        request_context=SimpleNamespace(request_id="req-1"),
    )
    server = SimpleNamespace(get_context=lambda: ctx)
    name, session = provenance.mcp_client_info(server)
    assert name == "claude-desktop"
    assert session and session != "req-1"  # a request is not a conversation


def test_self_reported_client_name_still_wins(monkeypatch):
    monkeypatch.setattr(provenance, "_process_chain",
                        lambda *a, **k: ["/Applications/Claude.app/Contents/Helpers/disclaimer"])
    ctx = SimpleNamespace(
        session=SimpleNamespace(client_params=SimpleNamespace(clientInfo=SimpleNamespace(name="claude-code"))),
        request_context=None,
    )
    assert provenance.mcp_client_info(SimpleNamespace(get_context=lambda: ctx))[0] == "claude-code"


def test_server_instructions_are_a_binding_protocol():
    from memee.mcp_server import mcp

    text = getattr(mcp, "instructions", None) or mcp._mcp_server.instructions
    for must in ("get_briefing", "memory_search", "decision_record",
                 "antipattern_check", "record_learnings", "no hooks"):
        assert must in text, must
    # docs/CONTENT_POLICY.md: declarative, no format demands, no imperatives
    for banned in ("[mem:<", "REQUIRED", "You must", "Always ", "Never "):
        assert banned not in text, banned


def test_doctor_counts_mcp_activity_for_hookless_clients(session, monkeypatch, tmp_path):
    from memee import config
    from memee.doctor import mcp_activity
    from memee.storage.models import SearchEvent

    db_path = tmp_path / "act.db"
    config.settings = config.Settings(db_path=db_path)
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))

    assert mcp_activity(("claude-desktop",)) == 0

    from memee.storage.database import get_engine, get_session, init_db
    s = get_session(init_db(get_engine(db_path)))
    try:
        s.add(SearchEvent(query_text="q", returned_count=0, actor_agent="claude-desktop",
                          created_at=datetime.now()))
        s.add(SearchEvent(query_text="old", returned_count=0, actor_agent="claude-desktop",
                          created_at=datetime.now() - timedelta(days=40)))
        s.add(SearchEvent(query_text="other", returned_count=0, actor_agent="cli",
                          created_at=datetime.now()))
        s.commit()
    finally:
        s.close()
    assert mcp_activity(("claude-desktop",)) == 1
