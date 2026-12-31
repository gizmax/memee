"""F2 personal layer — episodic memory.

An ``Episode`` is *what happened, when, and why* — a dated record, kept apart
from distilled knowledge (Memory) and work-in-flight (ContextBlob). Coverage:

  * ``record_episode`` classifies realm (personal-defaulting) + sensitivity,
    rejects the hard blocklist, redacts PII above the row's ceiling, audits;
  * ``timeline`` reads newest-first, brain- and realm-scoped, with personal
    withheld cross-agent by default;
  * ``link_episode`` cross-references a Memory / commit;
  * ``archive_stale_episodes`` folds away old episodes without deleting them;
  * MCP ``episode_record`` / ``timeline_read`` round-trip.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from memee.engine.episodes import (
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    archive_stale_episodes,
    link_episode,
    record_episode,
    timeline,
)
from memee.storage.audit import (
    ACTION_EPISODE_ARCHIVE,
    ACTION_EPISODE_RECORD,
)
from memee.storage.models import AuditEvent, Episode


def _run(coro):
    return asyncio.run(coro)


def _inject_session(monkeypatch, session):
    import memee.mcp_server as mod

    monkeypatch.setattr(mod, "_get_session", lambda: session)


# ── write path ─────────────────────────────────────────────────────────────


def test_record_basic_fields(session):
    ep = record_episode(
        session, "Shipped release", "v2.5 went out",
        detail="tagged and pushed", outcome="green build",
    )
    assert ep.id
    assert ep.status == STATUS_ACTIVE
    assert ep.title == "Shipped release"
    assert ep.outcome == "green build"
    assert ep.occurred_at is not None


def test_empty_title_rejected(session):
    with pytest.raises(ValueError):
        record_episode(session, "   ")


def test_realm_defaults_personal_when_unmarked(session):
    """An unmarked event is a personal event, not institutional knowledge."""
    ep = record_episode(session, "Went for a walk", "cleared my head")
    assert ep.realm == "personal"


def test_realm_project_on_work_marker(session):
    ep = record_episode(session, "Cola campaign kickoff", "the campaign begins")
    assert ep.realm == "project"


def test_realm_explicit_override(session):
    ep = record_episode(session, "Team retro", realm="professional")
    assert ep.realm == "professional"


def test_sensitivity_email_is_confidential(session):
    ep = record_episode(session, "Follow-up", detail="ping john@example.com")
    assert ep.sensitivity == "confidential"
    # PII at the row's own level is kept locally.
    assert "john@example.com" in ep.detail


def test_sensitivity_card_is_secret(session):
    ep = record_episode(session, "Bought a thing", detail="card 4111111111111111")
    assert ep.sensitivity == "secret"


def test_explicit_lower_sensitivity_redacts_pii(session):
    """Marking an episode internal scrubs PII that exceeds that ceiling."""
    ep = record_episode(
        session, "Note", detail="reach me at john@example.com",
        sensitivity="internal",
    )
    assert ep.sensitivity == "internal"
    assert "john@example.com" not in ep.detail
    assert "[REDACTED]" in ep.detail


def test_hard_blocklist_rejected(session):
    with pytest.raises(ValueError) as exc:
        record_episode(session, "leak", detail="my passport number is X12345678")
    assert "hard_blocked" in str(exc.value)


def test_credentials_hard_blocked(session):
    with pytest.raises(ValueError):
        record_episode(
            session, "oops",
            detail="token sk-abcdefghijklmnopqrstuvwxyz0123",
        )


def test_record_writes_audit_event(session):
    record_episode(session, "Did a thing")
    events = (
        session.query(AuditEvent)
        .filter(AuditEvent.action == ACTION_EPISODE_RECORD)
        .all()
    )
    assert len(events) == 1


# ── timeline ─────────────────────────────────────────────────────────────


def test_timeline_newest_first(session):
    now = datetime.now(timezone.utc)
    record_episode(session, "old", occurred_at=now - timedelta(days=3), realm="project")
    record_episode(session, "new", occurred_at=now - timedelta(hours=1), realm="project")
    tl = timeline(session)
    assert [e.title for e in tl] == ["new", "old"]


def test_timeline_hides_personal_by_default(session):
    record_episode(session, "personal event", realm="personal")
    record_episode(session, "project event", realm="project")
    titles = {e.title for e in timeline(session)}
    assert "project event" in titles
    assert "personal event" not in titles


def test_timeline_include_personal(session):
    record_episode(session, "personal event", realm="personal")
    titles = {e.title for e in timeline(session, include_personal=True)}
    assert "personal event" in titles


def test_timeline_explicit_realm_filter(session):
    record_episode(session, "p", realm="personal")
    record_episode(session, "w", realm="professional")
    titles = {e.title for e in timeline(session, realm="personal")}
    assert titles == {"p"}


def test_timeline_project_filter(session):
    record_episode(session, "a", project="/x", realm="project")
    record_episode(session, "b", project="/y", realm="project")
    titles = {e.title for e in timeline(session, project="/x")}
    assert titles == {"a"}


def test_timeline_since_filter(session):
    now = datetime.now(timezone.utc)
    record_episode(session, "ancient", occurred_at=now - timedelta(days=10), realm="project")
    record_episode(session, "recent", occurred_at=now - timedelta(hours=2), realm="project")
    titles = {e.title for e in timeline(session, since=now - timedelta(days=1))}
    assert titles == {"recent"}


def test_timeline_excludes_archived(session):
    ep = record_episode(session, "gone", realm="project")
    ep.status = STATUS_ARCHIVED
    session.commit()
    assert "gone" not in {e.title for e in timeline(session)}
    assert "gone" in {e.title for e in timeline(session, include_archived=True)}


# ── brain scoping ─────────────────────────────────────────────────────────


def test_episodes_are_brain_scoped(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    # One episode in a non-default brain.
    monkeypatch.setenv("MEMEE_BRAIN", "work")
    ensure_brain(session, "work")
    session.commit()
    record_episode(session, "work event", realm="project")
    assert {e.title for e in timeline(session)} == {"work event"}

    # Back in the default brain it is invisible.
    monkeypatch.delenv("MEMEE_BRAIN", raising=False)
    assert "work event" not in {e.title for e in timeline(session)}


# ── links + retention ─────────────────────────────────────────────────────


def test_link_episode_appends_ref(session):
    ep = record_episode(session, "learned something")
    link_episode(session, ep.id, "mem-abc", ref_type="memory")
    link_episode(session, ep.id, "mem-abc")  # dup is a no-op
    link_episode(session, ep.id, "deadbeef", ref_type="commit")
    refs = session.get(Episode, ep.id).refs
    assert {"type": "memory", "id": "mem-abc"} in refs
    assert {"type": "commit", "id": "deadbeef"} in refs
    assert len(refs) == 2


def test_link_unknown_episode_returns_none(session):
    assert link_episode(session, "nope", "mem-x") is None


def test_archive_stale_episodes(session):
    now = datetime.now(timezone.utc)
    fresh = record_episode(session, "fresh", occurred_at=now, realm="project")
    old = record_episode(
        session, "old", occurred_at=now - timedelta(days=400), realm="project"
    )
    n = archive_stale_episodes(session, ttl_days=180, now=now)
    assert n == 1
    assert session.get(Episode, old.id).status == STATUS_ARCHIVED
    assert session.get(Episode, fresh.id).status == STATUS_ACTIVE
    # Retention writes an audit event and never deletes.
    assert session.query(AuditEvent).filter(
        AuditEvent.action == ACTION_EPISODE_ARCHIVE
    ).count() == 1
    assert session.query(Episode).count() == 2


# ── MCP tools ─────────────────────────────────────────────────────────────


def test_mcp_episode_record_and_timeline(session, monkeypatch):
    from memee.mcp_server import episode_record, timeline_read

    _inject_session(monkeypatch, session)

    out = json.loads(_run(episode_record(
        title="Client call", summary="kickoff", realm="project",
    )))
    assert out["status"] == "recorded"
    assert out["episode"]["realm"] == "project"

    tl = json.loads(_run(timeline_read(realm="project")))
    assert tl["count"] == 1
    assert tl["episodes"][0]["title"] == "Client call"


def test_mcp_episode_record_hard_block(session, monkeypatch):
    from memee.mcp_server import episode_record

    _inject_session(monkeypatch, session)
    out = json.loads(_run(episode_record(
        title="leak", detail="passport number A12345678",
    )))
    assert out["status"] == "hard_blocked"


def test_mcp_timeline_hides_personal_by_default(session, monkeypatch):
    from memee.mcp_server import episode_record, timeline_read

    _inject_session(monkeypatch, session)
    _run(episode_record(title="private thing", realm="personal"))
    default = json.loads(_run(timeline_read()))
    assert default["count"] == 0
    withp = json.loads(_run(timeline_read(include_personal=True)))
    assert withp["count"] == 1


def test_record_episode_rejects_unknown_realm(session):
    """Realm is a privacy axis — a typo'd --realm must not be stored verbatim
    (loop iter 8, agent V)."""
    with pytest.raises(ValueError, match="unknown realm"):
        record_episode(session, "a title here", "some summary", realm="personl")


def test_record_episode_refused_on_pro_personal_off(session, monkeypatch):
    """F4: a personal episode must be refused on a Pro brain with the personal
    realm disabled — same gate every Memory write applies (loop iter 8, agent W)."""
    monkeypatch.setenv("MEMEE_EDITION", "pro")
    with pytest.raises(ValueError):
        record_episode(session, "wife's birthday", "celebrating at home",
                       realm="personal")
    assert session.query(Episode).filter(Episode.realm == "personal").count() == 0


def test_professional_episode_still_stored_on_pro(session, monkeypatch):
    monkeypatch.setenv("MEMEE_EDITION", "pro")
    ep = record_episode(session, "shipped the release",
                        "deployed v2 to production", realm="professional")
    assert ep.realm == "professional"


# ── from a commit ─────────────────────────────────────────────────────────
#
# A commit is the second event a developer reliably produces: dated, titled,
# already written in their own words. Opt-in on purpose — ``memee learn
# --commit-message`` mines the same commit for *lessons*; this records that
# the commit *happened*.


def test_episode_from_commit_splits_subject_and_body(session):
    from memee.engine.episodes import episode_from_commit

    ep = episode_from_commit(
        session,
        "fix(uploader): always pass a timeout to requests.post\n\n"
        "The worker hung forever and the queue backed up behind it.",
        project="/tmp/proj",
        files=["src/uploader.py", "tests/test_uploader.py"],
        actor="tom",
        sha="deadbeefcafe",
    )
    assert ep.title == "fix(uploader): always pass a timeout to requests.post"
    assert "queue backed up" in ep.summary
    assert "Files: src/uploader.py, tests/test_uploader.py" in ep.summary
    assert ep.project == "/tmp/proj"
    assert ep.actor == "tom"
    assert {"type": "commit", "id": "deadbeefcafe"} in ep.refs
    assert ep.status == STATUS_ACTIVE


def test_episode_from_commit_trims_a_runaway_subject(session):
    from memee.engine.episodes import _MAX_COMMIT_TITLE, episode_from_commit

    ep = episode_from_commit(session, "refactor: " + "x" * 400)
    assert len(ep.title) <= _MAX_COMMIT_TITLE
    assert ep.title.endswith("…")


def test_episode_from_commit_needs_a_message(session):
    from memee.engine.episodes import episode_from_commit

    with pytest.raises(ValueError, match="commit message"):
        episode_from_commit(session, "   ")


def test_episode_from_commit_honours_the_hard_blocklist(session):
    from memee.engine.episodes import episode_from_commit

    with pytest.raises(ValueError, match="hard_blocked"):
        episode_from_commit(
            session,
            "chore: record the passport number A1234567 for the visa form",
        )
    assert session.query(Episode).count() == 0


def test_cli_episode_from_commit(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from memee import config
    from memee.cli import cli
    from memee.storage.database import get_engine, get_session, init_db

    db_path = tmp_path / "commits.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    config.settings = config.Settings(db_path=db_path)

    result = CliRunner().invoke(cli, [
        "episode", "from-commit",
        "feat(export): stream the CSV instead of buffering it",
        "--sha", "abc1234", "--file", "src/memee/engine/export.py",
    ])
    assert result.exit_code == 0, result.output
    assert "Recorded episode" in result.stdout

    db = get_session(init_db(get_engine(db_path)))
    try:
        ep = db.query(Episode).one()
        assert ep.title == "feat(export): stream the CSV instead of buffering it"
        assert "export.py" in ep.summary
        assert {"type": "commit", "id": "abc1234"} in ep.refs
    finally:
        db.close()


# ── Privacy hardening (adversarial audit, 2026-09-02) ─────────────────────


def test_control_characters_never_reach_a_stored_episode(session):
    """MEDIUM-8: NUL/ESC/BEL in a mined title is ANSI injection in the CLI."""
    ep = record_episode(
        session,
        "Shipped\x1b[31m the release\x07",
        "summary with a \x00 NUL and a \x08 backspace",
        detail="detail\x1bc",
        realm="professional",
    )
    for field in (ep.title, ep.summary, ep.detail):
        assert not any(
            ch in field
            for ch in "\x00\x01\x07\x08\x0b\x0c\x1b\x1f\x7f"
        )
    # Legitimate text survives the strip.
    assert "Shipped" in ep.title and "release" in ep.title
    # Tabs and newlines are text, not control noise.
    keep = record_episode(session, "Two column\tnote here", "line1\nline2",
                          realm="professional")
    assert "\t" in keep.title and "\n" in keep.summary


def test_a_title_of_only_control_characters_is_refused(session):
    with pytest.raises(ValueError, match="needs a title"):
        record_episode(session, "\x00\x01\x02", realm="professional")


def test_episode_stores_the_owners_pii_but_shared_reads_redact_it(session):
    """HIGH-2: storage keeps the row honest; the sharing gate is on the read."""
    from memee.engine.episodes import describe as describe_episode

    ep = record_episode(
        session,
        "Booking confirmed with hotel@example.com",
        "call them on +420 777 123 456",
        realm="professional",
    )
    # The row keeps what its owner recorded, labelled honestly …
    assert "hotel@example.com" in ep.title
    assert ep.sensitivity == "confidential"
    # … the owner-local view shows it …
    assert "hotel@example.com" in describe_episode(ep)["title"]
    # … and the shared view does not.
    shared = describe_episode(ep, redact=True)
    assert "hotel@example.com" not in shared["title"]
    assert "[REDACTED]" in shared["title"]
    assert "777" not in shared["summary"]


def test_a_pinned_lower_sensitivity_still_redacts_at_write_time(session):
    ep = record_episode(
        session,
        "Ping hotel@example.com about the room",
        realm="professional",
        sensitivity="internal",
    )
    assert "hotel@example.com" not in ep.title
    assert "[REDACTED]" in ep.title


def test_mcp_timeline_read_redacts_pii(session, monkeypatch):
    """HIGH-2: MCP is a shared surface — it must not serve the raw row."""
    from memee.mcp_server import timeline_read

    _inject_session(monkeypatch, session)
    record_episode(session, "Mailed invoice to ucetni@firma.cz today",
                   realm="professional")

    out = json.loads(_run(timeline_read()))
    assert out["count"] == 1
    assert "ucetni@firma.cz" not in out["episodes"][0]["title"]
    assert "[REDACTED]" in out["episodes"][0]["title"]
    # The owner's own read is untouched.
    assert "ucetni@firma.cz" in timeline(session)[0].title


def test_mcp_timeline_read_withholds_secret_tier_rows(session, monkeypatch):
    from memee.mcp_server import timeline_read

    _inject_session(monkeypatch, session)
    ep = record_episode(session, "Paid the invoice",
                        "card 4111 1111 1111 1111 cleared",
                        realm="professional")
    assert ep.sensitivity == "secret"
    assert json.loads(_run(timeline_read()))["count"] == 0


def test_mcp_timeline_read_refuses_realm_personal_without_opt_in(session, monkeypatch):
    """MEDIUM-3: ``realm=`` was a bypass around ``include_personal``."""
    from memee.mcp_server import timeline_read

    _inject_session(monkeypatch, session)
    record_episode(session, "Dinner with my family", realm="personal")

    denied = json.loads(_run(timeline_read(realm="personal")))
    assert "error" in denied
    assert "include_personal" in denied["error"]
    assert "episodes" not in denied

    allowed = json.loads(
        _run(timeline_read(realm="personal", include_personal=True))
    )
    assert allowed["count"] == 1


# ── episode_from_commit realm (MEDIUM-6) ─────────────────────────────────


def test_a_work_commit_is_a_project_episode(session):
    from memee.engine.episodes import episode_from_commit

    ep = episode_from_commit(
        session,
        "fix(uploader): set a timeout on every requests.post call",
        files=["src/uploader.py"],
        sha="deadbeef",
    )
    assert ep.realm == "project"
    # …and therefore visible in the default (personal-withheld) timeline.
    assert [e.id for e in timeline(session)] == [ep.id]


def test_a_personal_commit_still_lands_personal(session):
    from memee.engine.episodes import episode_from_commit

    ep = episode_from_commit(
        session,
        "notes: my wife and kids picked the holiday dates",
    )
    assert ep.realm == "personal"
    assert timeline(session) == []
    assert [e.id for e in timeline(session, include_personal=True)] == [ep.id]


# ── per-session episode cap (2026-09-10) ──────────────────────────────────
#
# 199 episodes in 8 days from one MCP client = ``episode_record`` on nearly
# every step. Beyond ``MEMEE_EPISODES_PER_SESSION`` (default 3) per session
# and rolling hour, further calls fold into the session's newest episode.


def _mcp_episode(title, **kw):
    import memee.mcp_server as mod

    return json.loads(_run(mod.episode_record(title=title, **kw)))


@pytest.fixture
def capped(monkeypatch, session):
    _inject_session(monkeypatch, session)
    monkeypatch.setenv("MEMEE_SESSION", "sess-1")
    monkeypatch.delenv("MEMEE_EPISODES_PER_SESSION", raising=False)
    import memee.mcp_server as mod

    monkeypatch.setattr(mod, "_TRANSPORT", "http")  # no cwd project noise
    return session


def test_episode_cap_folds_the_fourth_step_into_the_newest(capped):
    out = [_mcp_episode(f"Step {i} of the terrain rework") for i in range(1, 4)]
    assert [o["status"] for o in out] == ["recorded"] * 3
    fourth = _mcp_episode("Step 4 collider re-baked")
    assert fourth["status"] == "merged", fourth
    assert fourth["episode_id"] == out[-1]["episode"]["id"]
    assert "folded" in fourth["message"]
    assert capped.query(Episode).count() == 3
    newest = capped.get(Episode, out[-1]["episode"]["id"])
    assert newest.summary.splitlines()[-1].endswith("Step 4 collider re-baked")
    assert newest.summary.splitlines()[-1].startswith("- ")
    # A fifth step lands under the fourth, still on the same row.
    fifth = _mcp_episode("Step 5 shipped the fix")
    assert fifth["status"] == "merged"
    assert capped.query(Episode).count() == 3
    assert "Step 5 shipped the fix" in capped.get(Episode, newest.id).summary


def test_a_different_session_gets_its_own_episodes(capped, monkeypatch):
    for i in range(3):
        assert _mcp_episode(f"Session one step {i}")["status"] == "recorded"
    assert _mcp_episode("Session one overflow")["status"] == "merged"
    monkeypatch.setenv("MEMEE_SESSION", "sess-2")
    assert _mcp_episode("Session two first event")["status"] == "recorded"
    assert capped.query(Episode).count() == 4


def test_cap_env_is_respected(capped, monkeypatch):
    monkeypatch.setenv("MEMEE_EPISODES_PER_SESSION", "1")
    assert _mcp_episode("Only episode of this session")["status"] == "recorded"
    assert _mcp_episode("Second becomes a line")["status"] == "merged"
    assert capped.query(Episode).count() == 1


def test_cli_episode_record_ignores_the_cap(capped, monkeypatch):
    import os

    from click.testing import CliRunner

    from memee import config
    from memee.cli import cli

    config.settings = config.Settings(db_path=os.environ["MEMEE_DB_PATH"])
    for i in range(5):
        res = CliRunner().invoke(cli, ["episode", "record", f"Human typed event {i}"])
        assert res.exit_code == 0, res.output
    capped.expire_all()
    assert capped.query(Episode).count() == 5


def test_no_session_id_keys_the_cap_on_the_agent_label(capped, monkeypatch):
    monkeypatch.delenv("MEMEE_SESSION", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.setenv("MEMEE_AGENT", "codex")
    for i in range(3):
        assert _mcp_episode(f"Agent-keyed step {i}")["status"] == "recorded"
    assert _mcp_episode("Agent-keyed overflow")["status"] == "merged"
    assert capped.query(Episode).count() == 3


def test_the_window_is_rolling(capped):
    from memee.engine.episodes import SESSION_WINDOW

    for i in range(3):
        assert _mcp_episode(f"Old step {i}")["status"] == "recorded"
    # Age the session's episodes past the window: a new hour, a new budget.
    stale = datetime.now(timezone.utc).replace(tzinfo=None) - SESSION_WINDOW - timedelta(minutes=1)
    for ep in capped.query(Episode).all():
        ep.created_at = stale
    capped.commit()
    assert _mcp_episode("Fresh step after an hour")["status"] == "recorded"
    assert capped.query(Episode).count() == 4


def test_merged_summary_is_capped_at_two_kilobytes():
    from memee.engine.episodes import MAX_MERGED_SUMMARY_CHARS, _fold_summary

    text = ""
    for i in range(200):
        text = _fold_summary(text, f"- 12:{i % 60:02d} step number {i} " + "x" * 40)
    assert len(text) <= MAX_MERGED_SUMMARY_CHARS
    lines = text.splitlines()
    assert lines[-1].startswith("- ") and "step number 199" in lines[-1]
    assert "step number 0 " not in text  # oldest lines dropped first


def test_record_episode_capped_requires_a_session_key(session):
    from memee.engine.episodes import record_episode_capped

    with pytest.raises(ValueError):
        record_episode_capped(session, "No key given", session_key="")


def test_an_event_filed_under_a_project_is_work(session):
    ep = record_episode(session, "Bases panel verified", project="Atlas")
    assert ep.realm == "project"
    assert [e.id for e in timeline(session)] == [ep.id]
    assert record_episode(session, "Dinner with my family", project="Atlas").realm == "personal"
    assert record_episode(session, "Panel done", project="Atlas", realm="personal").realm == "personal"
    assert record_episode(session, "Looked for a hotel in Prague").realm == "personal"


def test_mcp_guessed_project_does_not_publish_a_private_event(session, monkeypatch):
    import json

    from memee import mcp_server

    async def guessed(path):
        return path or "/work/atlas"

    monkeypatch.setattr(mcp_server, "_get_session", lambda: session)
    monkeypatch.setattr(mcp_server, "_default_project_path", guessed)
    monkeypatch.setattr(session, "close", lambda: None)
    unnamed = json.loads(_run(mcp_server.episode_record(title="Looked for a hotel in Prague")))
    named = json.loads(_run(mcp_server.episode_record(title="Panel verified", project="Atlas")))
    assert unnamed["episode"]["realm"] == "personal"
    assert named["episode"]["realm"] == "project"


def test_everyday_czech_is_not_family():
    from memee.storage.realms import classify_realm

    for text in ("mame tady lokalni server", "máme hotovo", "barva ma byt tmavsi", "má být", "má synchronní zápis"):
        assert classify_realm(text) != "personal", text
    for text in ("moje mama", "máma volala", "moje dcera", "má syna", "muj syn"):
        assert classify_realm(text) == "personal", text
