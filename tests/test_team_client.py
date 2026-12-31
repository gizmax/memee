"""``memee team`` without a team: it must cost nothing and touch nothing."""

import pytest
from click.testing import CliRunner

from memee import team
from memee.cli import cli
from memee.storage.models import Memory


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(team, "state_path", lambda: tmp_path / "team.json")
    return tmp_path


def test_without_a_team_nothing_starts(home, monkeypatch):
    monkeypatch.setattr(team.subprocess, "Popen", lambda *a, **k: pytest.fail("started"))
    assert team.sync_soon() is False
    assert not list(home.glob("team*"))


def test_a_background_sync_starts_once_in_ten_minutes(home, monkeypatch):
    started = []
    monkeypatch.setattr(team.subprocess, "Popen", lambda *a, **k: started.append(a))
    (home / "team.json").write_text('{"token": "x"}')
    assert [team.sync_soon(), team.sync_soon()] == [True, False]
    assert len(started) == 1


def test_commands_say_how_to_join(home):
    for args in (["status"], ["sync"], ["members"]):
        r = CliRunner().invoke(cli, ["team", *args])
        assert r.exit_code == 1 and "memee team join" in r.output


def test_an_own_note_has_no_label():
    assert team.label(Memory(title="x", content="y")) == ""
    assert team.label(Memory(context="an imported string")) == ""


def test_a_plain_http_address_is_refused(home):
    r = CliRunner().invoke(cli, ["team", "join", "http://team.example.com", "code"])
    assert r.exit_code == 1 and "not encrypted" in r.output
