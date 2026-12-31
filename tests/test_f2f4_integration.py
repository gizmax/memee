"""Integration regressions for the F2+F4 merge (personal layer + Pro edition).

Two real gaps found during integration smoke-testing and fixed:
  1. classify_realm missed Czech typed without diacritics ("mam rad" vs "mám rád").
  2. check_write_allowed only read Brain.policy, so MEMEE_EDITION=pro did not
     enforce the personal-realm-off default until a policy was written.
"""
from __future__ import annotations

import pytest

from memee.storage.realms import Realm, classify_realm


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Mam rad kavu z Etiopie", Realm.PERSONAL.value),          # no diacritics
        ("Mám rád kávu z Etiopie", Realm.PERSONAL.value),          # with diacritics
        ("bydlim v Praze", Realm.PERSONAL.value),
        ("nepouzivej eval na uzivatelsky vstup", Realm.PROFESSIONAL.value),
        ("aktualne delam na kampani pro klienta", Realm.PROJECT.value),
    ],
)
def test_classify_realm_diacritic_insensitive(text, expected):
    assert classify_realm(text) == expected


def test_pro_edition_env_blocks_personal(monkeypatch, tmp_path):
    """MEMEE_EDITION=pro must reject a personal-realm write via check_write_allowed,
    even with no explicit pro policy written to the brain."""
    from memee import plugins
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Memory

    monkeypatch.setenv("MEMEE_DB_PATH", str(tmp_path / "m.db"))
    session = get_session(init_db())
    try:
        personal = Memory(type="lesson", title="I like Ethiopian coffee",
                          content="personal preference", realm="personal")
        ok, reason = _check(plugins, personal, session)
        professional = Memory(type="pattern", title="Always log a correlation id",
                             content="for tracing", realm="professional")

        monkeypatch.setenv("MEMEE_EDITION", "pro")
        ok_p, reason_p = plugins.check_write_allowed(personal, session)
        ok_prof, _ = plugins.check_write_allowed(professional, session)
        assert ok_p is False and "personal realm is disabled" in (reason_p or "")
        assert ok_prof is True

        monkeypatch.setenv("MEMEE_EDITION", "personal")
        ok_personal, _ = plugins.check_write_allowed(personal, session)
        assert ok_personal is True
    finally:
        session.close()


def _check(plugins, memory, session):
    return plugins.check_write_allowed(memory, session)
