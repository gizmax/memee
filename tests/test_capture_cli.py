"""``memee capture`` — zero-friction manual capture (CLI half of "Send to Memee").

Pins the conventions the macOS service / URL scheme share with the CLI:
``captured`` tag, ``source_agent == "capture"``, derived title with the
``Captured: `` rescue prefix, the trailing ``Source:`` line, stdin input,
``--stage`` landing in the pen, tag merge + normalisation — and that the
hard blocklist stops a capture before anything is stored.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from memee.cli import cli
from memee.cli_capture import (
    CAPTURE_TAG,
    TITLE_PREFIX,
    app_slug,
    derive_title,
    normalize_tags,
)
from memee.storage.models import Memory


def _patch_db(tmp_path):
    """Point the CLI at an isolated DB (same shape as tests/test_provenance.py)."""
    from memee import config

    db_path = tmp_path / "capture.db"
    config.settings = config.Settings(db_path=db_path)
    return db_path


def _session(db_path):
    from memee.storage.database import get_engine, get_session, init_db

    return get_session(init_db(get_engine(db_path)))


@pytest.fixture
def runner(tmp_path):
    db_path = _patch_db(tmp_path)
    r = CliRunner()
    r.invoke(cli, ["init"])
    return r, db_path


LONG_TEXT = (
    "Retry budgets beat fixed retry counts for flaky upstreams. "
    "A budget caps the retry-to-request ratio fleet-wide, so a partial outage "
    "cannot amplify into a self-inflicted storm the way per-call retries do."
)


# ── pure conventions ──


def test_derive_title_first_sentence_trimmed():
    assert derive_title(LONG_TEXT) == "Retry budgets beat fixed retry counts for flaky upstreams."
    long_line = "word " * 40
    title = derive_title(long_line)
    assert title.endswith("…") and len(title) <= 81


def test_derive_title_prefixes_short_text():
    assert derive_title("hi there") == f"{TITLE_PREFIX}hi there"
    assert len(derive_title("ok")) >= 10


def test_normalize_tags_and_slug():
    assert normalize_tags(["Python, API", " python ", "Data Viz"]) == ["python", "api", "data-viz"]
    assert app_slug("Google Chrome") == "google-chrome"
    assert app_slug("") == "unknown"


# ── CLI ──


def test_text_arg_records_captured_observation(runner):
    r, db_path = runner
    result = r.invoke(cli, ["capture", LONG_TEXT])
    assert result.exit_code == 0, result.output
    assert "[mem:" in result.output

    session = _session(db_path)
    try:
        memory = session.query(Memory).one()
        assert memory.type == "observation"
        assert memory.source_agent == "capture"
        assert CAPTURE_TAG in memory.tags
        assert memory.title == "Retry budgets beat fixed retry counts for flaky upstreams."
        assert memory.content.startswith(LONG_TEXT)
        assert "\n\nSource: " in memory.content
        assert memory.status == "active"
        assert memory.realm is not None
        assert result.output.strip().endswith(f"[mem:{memory.id[:8]}]")
    finally:
        session.close()


def test_stdin_is_the_text_when_no_arg(runner):
    r, db_path = runner
    result = r.invoke(cli, ["capture"], input=LONG_TEXT + "\n")
    assert result.exit_code == 0, result.output

    session = _session(db_path)
    try:
        memory = session.query(Memory).one()
        assert memory.content.startswith(LONG_TEXT)
    finally:
        session.close()


def test_empty_input_exits_1(runner):
    r, db_path = runner
    result = r.invoke(cli, ["capture"], input="   \n")
    assert result.exit_code == 1
    session = _session(db_path)
    try:
        assert session.query(Memory).count() == 0
    finally:
        session.close()


def test_short_text_passes_the_gate_with_prefix(runner):
    r, db_path = runner
    result = r.invoke(cli, ["capture", "ship it"])
    assert result.exit_code == 0, result.output

    session = _session(db_path)
    try:
        memory = session.query(Memory).one()
        assert memory.title == f"{TITLE_PREFIX}ship it"
        assert len(memory.content) >= 15
    finally:
        session.close()


def test_hard_blocked_text_is_never_stored(runner):
    r, db_path = runner
    result = r.invoke(
        cli, ["capture", "Client onboarding: passport number A12345678 goes on the invoice"],
    )
    assert result.exit_code == 1
    assert "Not saved" in result.output
    session = _session(db_path)
    try:
        assert session.query(Memory).count() == 0
    finally:
        session.close()


def test_gate_rejection_prints_reasons_and_exits_1(runner):
    r, db_path = runner
    # "reminder" in the title trips the gate's garbage-pattern rule.
    result = r.invoke(cli, ["capture", "--title", "Reminder for tomorrow morning", LONG_TEXT])
    assert result.exit_code == 1
    assert "Not saved" in result.output
    assert "actionable" in result.output
    session = _session(db_path)
    try:
        assert session.query(Memory).count() == 0
    finally:
        session.close()


def test_stage_lands_in_the_pen(runner):
    r, db_path = runner
    result = r.invoke(cli, ["capture", "--stage", LONG_TEXT])
    assert result.exit_code == 0, result.output
    assert "[staged]" in result.output

    session = _session(db_path)
    try:
        memory = session.query(Memory).one()
        assert memory.status == "staged"
    finally:
        session.close()


def test_tags_are_merged_and_normalized(runner):
    r, db_path = runner
    result = r.invoke(
        cli,
        ["capture", "--tags", "Python, Reliability,captured, python", "--source", "Safari",
         LONG_TEXT],
    )
    assert result.exit_code == 0, result.output

    session = _session(db_path)
    try:
        memory = session.query(Memory).one()
        assert memory.tags == ["captured", "app:safari", "python", "reliability"]
        assert "Source: Safari · " in memory.content
    finally:
        session.close()


def test_realm_option_pins_the_realm(runner):
    r, db_path = runner
    result = r.invoke(cli, ["capture", "--realm", "personal", LONG_TEXT])
    assert result.exit_code == 0, result.output
    session = _session(db_path)
    try:
        memory = session.query(Memory).one()
        assert str(getattr(memory.realm, "value", memory.realm)) == "personal"
    finally:
        session.close()
