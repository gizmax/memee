"""First-run onboarding wizard: edition → agents → categories.

The wizard's job is to leave the brain's policy reflecting the user's two
key choices — which edition, and which realms to remember (with personal kept
private by default). These tests drive the pieces directly with stubbed input;
the noisy UI and the network/schedule steps are not exercised here.
"""

from __future__ import annotations

import builtins

import pytest

from memee import installer
from memee.storage import database as db


@pytest.fixture
def wiz_db(session, db_engine, monkeypatch):
    monkeypatch.setattr(db, "init_db", lambda *a, **k: db_engine)
    monkeypatch.setattr(db, "get_session", lambda *a, **k: session)
    installer.SETUP_FLAGS = {"no_hooks": True, "dry_run": False}
    return session


def _answers(monkeypatch, answers):
    it = iter(answers)
    monkeypatch.setattr(builtins, "input", lambda *a, **k: next(it, ""))


def test_choose_edition_maps_choice(monkeypatch):
    _answers(monkeypatch, ["1"])
    assert installer._choose_edition() == "personal"
    _answers(monkeypatch, ["2"])
    assert installer._choose_edition() == "pro"


def test_personal_defaults_keep_all_realms_private(monkeypatch):
    # Accept realm defaults (empty toggle), then decline personal sharing.
    _answers(monkeypatch, ["", "n"])
    realms, share_personal = installer._choose_categories("personal")
    assert set(realms) == {"professional", "personal", "project"}
    assert share_personal is False


def test_pro_defaults_drop_personal(monkeypatch):
    _answers(monkeypatch, [""])   # accept defaults; no personal prompt fires
    realms, share_personal = installer._choose_categories("pro")
    assert set(realms) == {"professional", "project"}
    assert "personal" not in realms
    assert share_personal is False


def test_toggling_off_personal_still_keeps_professional(monkeypatch):
    # Toggle #2 (personal) off, then there's no personal-sharing prompt.
    _answers(monkeypatch, ["2"])
    realms, _ = installer._choose_categories("personal")
    assert "personal" not in realms
    assert "professional" in realms      # professional is the floor


def test_persist_writes_edition_and_realms_to_policy(wiz_db):
    from memee.edition import current_edition
    from memee.storage.models import Brain, current_brain_id

    installer._persist_onboarding_policy(
        "pro", ["professional", "project"], share_personal=False)

    b = wiz_db.get(Brain, current_brain_id())
    assert b.policy["edition"] == "pro"
    assert set(b.policy["allowed_realms"]) == {"professional", "project"}
    assert b.policy["sharing"]["personal"] is False
    assert current_edition(wiz_db) == "pro"


def test_persist_personal_sharing_flag_is_honoured(wiz_db):
    from memee.storage.models import Brain, current_brain_id

    installer._persist_onboarding_policy(
        "personal", ["professional", "personal", "project"], share_personal=True)

    b = wiz_db.get(Brain, current_brain_id())
    assert b.policy["sharing"]["personal"] is True
