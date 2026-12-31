"""F4 — Memee Pro edition detection + admin personal-realm switch.

Covers:
  * ``edition.current_edition`` resolution (default / env / policy / plugin)
  * ``edition.edition_defaults`` for both editions
  * ``plugins.check_write_allowed`` enforcing the personal-realm-off policy
  * backward compatibility: personal edition rejects nothing extra
"""

from __future__ import annotations


from memee import edition, plugins
from memee.storage.brains import ensure_brain
from memee.storage.models import Brain, Memory, MemoryType, current_brain_id


def _set_policy(session, policy: dict) -> None:
    ensure_brain(session, "default")
    brain = session.get(Brain, current_brain_id())
    brain.policy = policy
    session.commit()


# ── current_edition ────────────────────────────────────────────────────


def test_default_edition_is_personal(session, monkeypatch):
    monkeypatch.delenv("MEMEE_EDITION", raising=False)
    assert edition.current_edition() == "personal"
    assert edition.current_edition(session) == "personal"


def test_env_forces_pro(monkeypatch):
    monkeypatch.setenv("MEMEE_EDITION", "pro")
    assert edition.current_edition() == "pro"


def test_env_forces_personal_even_with_pro_policy(session, monkeypatch):
    # Env is authoritative in both directions: a pro policy is overridden.
    _set_policy(session, edition.edition_defaults("pro"))
    monkeypatch.setenv("MEMEE_EDITION", "personal")
    assert edition.current_edition(session) == "personal"


def test_policy_edition_pro_detected(session, monkeypatch):
    monkeypatch.delenv("MEMEE_EDITION", raising=False)
    _set_policy(session, edition.edition_defaults("pro"))
    assert edition.current_edition(session) == "pro"


def test_policy_edition_pro_ignored_without_session(monkeypatch):
    # Without a session there is no policy to read → personal (unless plugin).
    monkeypatch.delenv("MEMEE_EDITION", raising=False)
    assert edition.current_edition() == "personal"


def test_multi_user_plugin_detected_as_pro(session, monkeypatch):
    monkeypatch.delenv("MEMEE_EDITION", raising=False)
    original = plugins.get("visible_memories")

    def _fake_visible(session, base_query=None, user_id=None):
        return base_query

    plugins.register("visible_memories", _fake_visible)
    try:
        assert plugins.is_multi_user_active() is True
        assert edition.current_edition() == "pro"
    finally:
        plugins.register("visible_memories", original)
    assert plugins.is_multi_user_active() is False


# ── edition_defaults ───────────────────────────────────────────────────


def test_personal_defaults_all_realms_personal_sharing_off():
    pol = edition.edition_defaults("personal")
    assert pol["edition"] == "personal"
    assert set(pol["allowed_realms"]) == {"professional", "personal", "project"}
    assert pol["sharing"]["personal"] is False


def test_pro_defaults_personal_realm_off_promotion_on():
    pol = edition.edition_defaults("pro")
    assert pol["edition"] == "pro"
    assert "personal" not in pol["allowed_realms"]
    assert set(pol["allowed_realms"]) == {"professional", "project"}
    assert pol["sharing"]["personal"] is False
    assert pol["promotion"] == {"team": True, "org": True}


# ── check_write_allowed ─────────────────────────────────────────────────


def _mem(realm: str) -> Memory:
    return Memory(
        type=MemoryType.PATTERN.value,
        title="A memory to gate",
        content="content that is long enough",
        realm=realm,
    )


def test_write_allowed_personal_edition_allows_personal(session):
    # Default (no policy) = personal edition, every realm allowed.
    ok, reason = plugins.check_write_allowed(_mem("personal"), session)
    assert ok is True
    assert reason is None


def test_write_rejected_personal_realm_in_pro(session):
    _set_policy(session, edition.edition_defaults("pro"))
    ok, reason = plugins.check_write_allowed(_mem("personal"), session)
    assert ok is False
    assert "personal realm is disabled by your organization's policy" in reason


def test_write_allowed_professional_realm_in_pro(session):
    _set_policy(session, edition.edition_defaults("pro"))
    ok, reason = plugins.check_write_allowed(_mem("professional"), session)
    assert ok is True
    assert reason is None


def test_write_allowed_project_realm_in_pro(session):
    _set_policy(session, edition.edition_defaults("pro"))
    ok, reason = plugins.check_write_allowed(_mem("project"), session)
    assert ok is True


def test_check_write_fail_open_without_session():
    ok, reason = plugins.check_write_allowed(_mem("personal"), None)
    assert ok is True and reason is None


def test_check_write_fail_open_unclassified(session):
    _set_policy(session, edition.edition_defaults("pro"))
    m = _mem("professional")
    m.realm = None  # classification hasn't run yet
    ok, reason = plugins.check_write_allowed(m, session)
    assert ok is True and reason is None


def test_backward_compat_no_policy_allows_all_realms(session):
    # A brain created before F4 (NULL policy) must reject nothing extra.
    for realm in ("professional", "personal", "project"):
        ok, _ = plugins.check_write_allowed(_mem(realm), session)
        assert ok is True, realm
