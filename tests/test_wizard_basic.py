"""The non-technical wizard branch (``_setup_basic``) — v2.4.19.

The guarantee under test is the one the audit cared about: the
``Just me and the Claude app`` path must NOT finish with an empty
database. It creates the tenant Org/Project and installs the ``starter``
pack, so ``record``/``search`` show value from minute one.

The noisy UI helpers (prompts, spinners, the connector network step) are
stubbed; the DB is redirected to the per-test fixture.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func

from memee import installer
from memee.storage import database as db
from memee.storage.models import Memory


@pytest.fixture
def quiet_wizard(session, db_engine, monkeypatch):
    """Redirect the wizard's DB to the fixture and silence its UI."""
    monkeypatch.setattr(db, "init_db", lambda *a, **k: db_engine)
    monkeypatch.setattr(db, "get_session", lambda *a, **k: session)
    monkeypatch.setattr(installer, "_ask", lambda *a, **k: "tester")
    monkeypatch.setattr(installer, "_progress", lambda *a, **k: None)
    monkeypatch.setattr(installer, "_connector_step", lambda dry_run=False: {})
    installer.SETUP_FLAGS = {"no_hooks": False, "dry_run": False}
    return session


def test_basic_path_leaves_a_non_empty_db(quiet_wizard, capsys):
    session = quiet_wizard
    assert session.query(func.count(Memory.id)).scalar() == 0

    installer._setup_basic()

    # The whole point: not empty afterward.
    count = session.query(func.count(Memory.id)).scalar()
    assert count >= 8, "basic wizard path finished with a near-empty DB"


def test_basic_path_ends_on_the_connectors_screen(quiet_wizard, capsys):
    installer._setup_basic()
    out = capsys.readouterr().out
    assert "Settings → Connectors" in out


def test_basic_path_dry_run_writes_nothing(session, db_engine, monkeypatch):
    monkeypatch.setattr(db, "init_db", lambda *a, **k: db_engine)
    monkeypatch.setattr(db, "get_session", lambda *a, **k: session)
    monkeypatch.setattr(installer, "_ask", lambda *a, **k: "tester")
    monkeypatch.setattr(installer, "_progress", lambda *a, **k: None)
    monkeypatch.setattr(installer, "_connector_step", lambda dry_run=False: {})
    installer.SETUP_FLAGS = {"no_hooks": False, "dry_run": True}

    installer._setup_basic()
    # Dry run: the Org/Project scaffold may be created, but no seed pack
    # memories are imported.
    assert session.query(func.count(Memory.id)).scalar() == 0


def test_ask_returns_default_on_non_interactive_stdin(monkeypatch):
    """`memee setup` must not abort on its first prompt when stdin is not a
    keyboard (CI / piped) — _ask returns the default/first option on EOF
    (loop iter 7, agent T)."""
    import builtins

    from memee import installer

    def _eof(*a, **k):
        raise EOFError

    monkeypatch.setattr(builtins, "input", _eof)
    assert installer._ask("your name", default="anon") == "anon"
    assert installer._ask("pick one", options=["first", "second"]) == "first"
