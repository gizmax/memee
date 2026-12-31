"""Tests for the F3 desktop memory-hub helpers on the menubar.

Like the rest of the bar suite these exercise the *pure / DB-backed helper*
functions, never the rumps run loop (which needs a WindowServer). The menu
wiring in ``_build_app`` is a thin shell over these helpers, so covering the
helpers covers the logic that matters.

Every helper takes an explicit ``session`` and is driven against a fresh
temp DB (isolated ``$HOME`` comes from the autouse conftest fixture).
"""

from __future__ import annotations

import pytest

from memee.bar import app as bar_app


# ── Fixture: a fresh DB + session with the default brain seeded ──


@pytest.fixture
def hub_session(tmp_path, monkeypatch):
    """A session on a private DB, with ``settings.db_path`` pointed at it.

    Pointing ``settings`` (not just ``$MEMEE_DB_PATH``) matters: the
    ``bar_status_lines`` path opens its *own* session via ``init_db()``,
    which reads ``settings.db_path``. So both the passed-in session and the
    helper-opened one hit the same file.
    """
    db_path = tmp_path / "hub.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMEE_HOME", str(tmp_path))

    from memee import config as cfg

    monkeypatch.setattr(cfg, "settings", cfg.Settings(db_path=db_path))

    from memee.storage.brains import ensure_brain
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)
    ensure_brain(session, "default")
    session.commit()
    yield session
    session.close()


def _add_memory(session, *, realm: str, title: str) -> None:
    from memee.storage.models import Memory

    session.add(
        Memory(
            type="pattern",
            title=title,
            content=f"{title} — content with WHY and WHEN it applies",
            realm=realm,
            brain_id="default",
        )
    )
    session.commit()


# ── hub_realm_summary / hub_realm_line ──


def test_realm_summary_empty_is_all_zero(hub_session):
    summary = bar_app.hub_realm_summary(hub_session)
    assert summary["professional"] == 0
    assert summary["personal"] == 0
    assert summary["project"] == 0
    assert summary["total"] == 0
    assert summary["edition"] == "personal"
    assert summary["personal_allowed"] is True


def test_realm_summary_counts_per_realm(hub_session):
    _add_memory(hub_session, realm="professional", title="Pool DB connections")
    _add_memory(hub_session, realm="professional", title="Index the FK column")
    _add_memory(hub_session, realm="personal", title="I like DI over globals")
    _add_memory(hub_session, realm="project", title="Ship the Cola campaign")

    summary = bar_app.hub_realm_summary(hub_session)
    assert summary["professional"] == 2
    assert summary["personal"] == 1
    assert summary["project"] == 1
    assert summary["total"] == 4


def test_realm_summary_null_realm_counts_as_professional(hub_session):
    # A legacy row with a NULL realm must fall into professional (F1 default).
    from memee.storage.models import Memory

    hub_session.add(
        Memory(type="pattern", title="Legacy row", content="no realm set here yet",
               realm=None, brain_id="default")
    )
    hub_session.commit()
    summary = bar_app.hub_realm_summary(hub_session)
    assert summary["professional"] == 1


def test_realm_line_earned_silence_when_empty(hub_session):
    assert bar_app.hub_realm_line(bar_app.hub_realm_summary(hub_session)) == ""


def test_realm_line_formats_counts(hub_session):
    _add_memory(hub_session, realm="professional", title="A pattern")
    _add_memory(hub_session, realm="personal", title="A preference")
    line = bar_app.hub_realm_line(bar_app.hub_realm_summary(hub_session))
    assert line == "Memory: 1 professional · 1 personal · 0 project"


# ── hub_profile_lines ──


def test_profile_lines_empty_is_earned_silence(hub_session):
    assert bar_app.hub_profile_lines(hub_session) == []


def test_profile_lines_render_facts_pinned_first(hub_session):
    from memee.engine.profile import set_fact

    set_fact(hub_session, "timezone", "Europe/Prague")
    set_fact(hub_session, "name", "Tom", pinned=True)

    lines = bar_app.hub_profile_lines(hub_session)
    assert len(lines) == 2
    # Pinned fact sorts first and carries the pin glyph.
    assert lines[0].startswith("📌 name: Tom")
    assert any(ln.endswith("Europe/Prague") for ln in lines)


def test_profile_lines_truncate_long_content(hub_session):
    from memee.engine.profile import set_fact

    set_fact(hub_session, "bio", "x" * 200)
    line = bar_app.hub_profile_lines(hub_session)[0]
    assert line.endswith("…")
    assert len(line) < 100


# ── hub_recent_episodes ──


def test_recent_episodes_empty_is_earned_silence(hub_session):
    assert bar_app.hub_recent_episodes(hub_session) == []


def test_recent_episodes_lists_titles_with_relative_time(hub_session):
    from memee.engine.episodes import record_episode

    record_episode(hub_session, "Shipped the release", "all green",
                   realm="professional")
    lines = bar_app.hub_recent_episodes(hub_session)
    assert len(lines) == 1
    assert lines[0].startswith("Shipped the release (")
    assert "ago" in lines[0] or "just now" in lines[0]


def test_recent_episodes_respect_personal_policy(hub_session):
    """Personal episodes stay out of the default (cross-agent) timeline."""
    from memee.engine.episodes import record_episode

    record_episode(hub_session, "Work milestone hit", realm="professional")
    record_episode(hub_session, "Dinner with family", realm="personal")

    lines = bar_app.hub_recent_episodes(hub_session)
    joined = "\n".join(lines)
    assert "Work milestone hit" in joined
    assert "Dinner with family" not in joined  # personal withheld by policy


# ── hub_sharing_snapshot / hub_sharing_line / hub_set_personal_sharing ──


def test_sharing_snapshot_default_off(hub_session):
    snap = bar_app.hub_sharing_snapshot(hub_session)
    assert snap["personal_allowed"] is True
    assert snap["sharing_on"] is False
    assert bar_app.hub_sharing_line(snap) == (
        "Share personal memory across agents: OFF"
    )


def test_toggle_personal_sharing_writes_policy(hub_session):
    new_state = bar_app.hub_set_personal_sharing(hub_session, True)
    assert new_state is True

    # Reflected in a fresh policy read (persisted to Brain.policy).
    from memee.storage.realms import current_brain_policy

    pol = current_brain_policy(hub_session)
    assert pol["sharing"]["personal"] is True

    snap = bar_app.hub_sharing_snapshot(hub_session)
    assert snap["sharing_on"] is True
    assert bar_app.hub_sharing_line(snap).endswith("ON")

    # And back off again.
    assert bar_app.hub_set_personal_sharing(hub_session, False) is False
    assert current_brain_policy(hub_session)["sharing"]["personal"] is False


def test_pro_edition_disables_personal_realm(hub_session, monkeypatch):
    monkeypatch.setenv("MEMEE_EDITION", "pro")

    summary = bar_app.hub_realm_summary(hub_session)
    assert summary["edition"] == "pro"
    assert summary["personal_allowed"] is False

    snap = bar_app.hub_sharing_snapshot(hub_session)
    assert snap["personal_allowed"] is False
    assert bar_app.hub_sharing_line(snap) == (
        "Share personal memory: disabled by org policy"
    )

    # The toggle is a no-op under org policy — never overrides it.
    assert bar_app.hub_set_personal_sharing(hub_session, True) is False
    from memee.storage.realms import current_brain_policy

    assert current_brain_policy(hub_session)["sharing"].get("personal") in (None, False)


def test_pro_edition_admin_reenabled_personal(hub_session, monkeypatch):
    """An admin re-listing personal in allowed_realms flips it back on."""
    monkeypatch.setenv("MEMEE_EDITION", "pro")

    from memee.storage.models import Brain, current_brain_id

    brain = hub_session.get(Brain, current_brain_id())
    brain.policy = {
        "allowed_realms": ["professional", "project", "personal"],
    }
    hub_session.commit()

    snap = bar_app.hub_sharing_snapshot(hub_session)
    assert snap["personal_allowed"] is True
    # Now the toggle works even in Pro.
    assert bar_app.hub_set_personal_sharing(hub_session, True) is True


# ── parse_profile_input (drives the "Edit profile…" window) ──


@pytest.mark.parametrize(
    "text,expected",
    [
        ("city = Prague", ("city", "Prague")),
        ("note: hello there", ("note", "hello there")),
        ("topic\nmulti line content", ("topic", "multi line content")),
        ("  spaced = value  ", ("spaced", "value")),
        ("email = a@b.com", ("email", "a@b.com")),  # ':' not first → '=' wins
    ],
)
def test_parse_profile_input_valid(text, expected):
    assert bar_app.parse_profile_input(text) == expected


@pytest.mark.parametrize("text", ["", "   ", None, "justatopic", "= nocontent", ": x"])
def test_parse_profile_input_rejects_incomplete(text):
    assert bar_app.parse_profile_input(text) is None


# ── bar_status_lines gains the edition + realm summary ──


def test_bar_status_lines_includes_edition_and_sharing(hub_session, monkeypatch):
    _add_memory(hub_session, realm="professional", title="A shared pattern")

    monkeypatch.setattr(bar_app, "read_state", lambda: {})
    monkeypatch.setattr(bar_app, "_read_connector_status", lambda: {})

    lines = bar_app.bar_status_lines()
    joined = "\n".join(lines)
    assert "Edition: personal" in joined
    assert "Memory: 1 professional" in joined
    assert "Share personal memory across agents: OFF" in joined


def test_bar_status_lines_realm_earned_silence_when_empty(hub_session, monkeypatch):
    monkeypatch.setattr(bar_app, "read_state", lambda: {})
    monkeypatch.setattr(bar_app, "_read_connector_status", lambda: {})

    lines = bar_app.bar_status_lines()
    joined = "\n".join(lines)
    assert "Edition: personal" in joined
    # No memories → the "Memory: …" realm line is hidden (earned silence).
    assert "Memory:" not in joined
