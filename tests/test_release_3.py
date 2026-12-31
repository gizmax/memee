"""What a first-time user meets: no hanging probe, no false warnings, all packs."""

from __future__ import annotations

import logging
import sys
import tomllib
from pathlib import Path

from click.testing import CliRunner

from memee import connector, installer
from memee.cli import cli
from memee.engine import embeddings
from memee.engine.packs import list_seed_packs

ROOT = Path(__file__).resolve().parent.parent


def test_a_probe_that_never_answers_is_given_up(monkeypatch):
    """`tailscale funnel status` hangs while Tailscale is stopped."""
    monkeypatch.setattr(connector, "RUN_TIMEOUT", 0.2)
    rc, out = connector._run([sys.executable, "-c", "import time; time.sleep(30)"])
    assert rc == 124
    assert "did not answer" in out


def test_opening_a_funnel_gets_more_time(monkeypatch):
    seen = []

    class Done:
        returncode, stdout, stderr = 0, "", ""

    monkeypatch.setattr(
        connector.subprocess, "run", lambda args, **kw: seen.append(kw["timeout"]) or Done()
    )
    connector._run(["tailscale", "funnel", "status"])
    connector._run(["tailscale", "funnel", "--bg", "7877"])
    assert seen == [connector.RUN_TIMEOUT, connector.FUNNEL_TIMEOUT]


def test_plain_install_without_the_model_is_not_a_warning(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    for name, value in (("_model", None), ("_model_name", None), ("_model_load_failed", False)):
        monkeypatch.setattr(embeddings, name, value)
    # `None` in sys.modules raises ModuleNotFoundError, like a missing package.
    with caplog.at_level(logging.INFO, logger=embeddings.logger.name):
        assert embeddings.get_model() is None
    levels = {r.levelno for r in caplog.records if "embedding model" in r.getMessage()}
    assert levels == {logging.INFO}


def test_every_seed_pack_ships_in_the_wheel():
    """The setup wizard installs `starter`; it was missing from the wheel."""
    conf = tomllib.loads((ROOT / "pyproject.toml").read_text())
    shipped = conf["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    names = {Path(k).stem for k in shipped}
    assert names == {p.stem for p in (ROOT / "packs" / "seed").glob("*.memee")}


def test_pack_list_names_what_can_be_installed(monkeypatch):
    monkeypatch.setattr("memee.engine.packs.list_installed", lambda: [])
    out = CliRunner().invoke(cli, ["pack", "list"]).output
    for name in list_seed_packs():
        assert name in out


def test_setup_never_opens_the_connector_without_a_yes(monkeypatch, capsys):
    """The address is public, so Enter and a piped setup both mean no."""
    monkeypatch.setattr(connector, "_platform", lambda: "darwin")
    monkeypatch.setattr(connector, "find_tailscale", lambda: "/usr/bin/tailscale")
    monkeypatch.setattr(connector, "connector_up", lambda *a, **k: 1 / 0)
    for answer in ("", EOFError()):
        def ask(_prompt, answer=answer):
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr("builtins.input", ask)
        assert installer._connector_step() == {}
    assert "reachable from the internet" in capsys.readouterr().out


def test_one_version_everywhere():
    import memee

    conf = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert conf["project"]["version"] == memee.__version__


def test_the_mcp_library_stays_on_the_api_we_use():
    """mcp 2.x has no FastMCP: an open range broke every new install."""
    from packaging.requirements import Requirement

    conf = tomllib.loads((ROOT / "pyproject.toml").read_text())
    reqs = {r.name: r for r in map(Requirement, conf["project"]["dependencies"])}
    assert not reqs["mcp"].specifier.contains("2.0.0")
    assert "numpy" in reqs


def test_cli_decisions_and_warnings_are_audited(tmp_path, monkeypatch):
    """`memee proof` counts records from the audit; two of three were missing."""
    import sqlite3

    from memee.config import settings

    db = tmp_path / "m.db"
    monkeypatch.setattr(settings, "db_path", db)
    monkeypatch.setenv("MEMEE_DB_PATH", str(db))
    run = CliRunner().invoke
    first = run(cli, ["decide", "SQLite for the store", "--over", "Postgres", "--reason",
                      "one user and no server to run"])
    second = run(cli, ["warn", "Never eval user input", "--trigger", "eval on request data",
                       "--consequence", "remote code execution"])
    assert first.exit_code == second.exit_code == 0, first.output + second.output
    rows = sqlite3.connect(db).execute(
        "select count(*) from audit_events where action = 'record'").fetchone()
    assert rows == (2,)
