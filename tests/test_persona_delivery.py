"""The persona delivers itself.

``memee persona export`` only helps the person who remembers to paste it. These
tests cover the delivery half: doctor writing the persona into every agent that
reads a file (cloud clients AND local harnesses), ``memee inject --persona``
putting it in a project's CLAUDE.md, and the MCP-only harnesses coming back
with a receipt that names ``memee://persona`` rather than a guessed path.

``$HOME`` is redirected at a tmp path by the autouse ``_isolate_home`` fixture
in conftest, and every path here is under tmp_path — no real agent config is
ever opened.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from memee.agent_instructions import PERSONA_BEGIN, PERSONA_END
from memee.engine.profile import set_fact
from memee.storage.models import MaturityLevel, Memory, MemoryType


@pytest.fixture
def own_db(tmp_path, monkeypatch):
    """A private DB with ``settings.db_path`` pointed at it.

    Pointing ``settings`` (not just ``$MEMEE_DB_PATH``) matters: doctor's
    persona pass opens its *own* session via ``init_db()``, which reads
    ``settings.db_path``. Both sessions must hit the same file or the persona
    doctor renders would be empty while the test's looks full.
    """
    db_path = tmp_path / "persona.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMEE_HOME", str(tmp_path))

    from memee import config as cfg

    monkeypatch.setattr(cfg, "settings", cfg.Settings(db_path=db_path))

    from memee.storage.brains import ensure_brain
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    ensure_brain(session, "default")
    session.commit()
    yield session
    session.close()


@pytest.fixture
def blank(own_db):
    """A brand-new install: the persona has nothing to say yet."""
    return own_db


@pytest.fixture
def primed(own_db):
    """A brain with enough in it that the persona has something to say."""
    session = own_db
    set_fact(session, "name", "Tom Hartmann", pinned=True)
    set_fact(session, "working style", "concise, opinionated answers")
    session.add(Memory(
        type=MemoryType.DECISION.value,
        title="Postgres over MySQL for every new service",
        content="JSONB and the concurrency story win; migrations are cheaper.",
        tags=["db"],
        maturity=MaturityLevel.CANON.value,
        confidence_score=0.92,
        validation_count=13,
        project_count=6,
        realm="professional",
    ))
    session.commit()
    return session


def _fake_tools(monkeypatch, rows):
    from memee import doctor

    monkeypatch.setattr(doctor, "detect_ai_tools", lambda: rows)


# ── doctor.install_persona_all ──────────────────────────────────────────


def test_persona_lands_in_every_detected_clients_instruction_file(
    primed, tmp_path, monkeypatch
):
    import memee.agent_instructions as ai
    from memee import doctor

    codex = tmp_path / ".codex" / "AGENTS.md"
    gemini = tmp_path / ".gemini" / "GEMINI.md"
    monkeypatch.setattr(
        ai, "instruction_targets",
        lambda: {"codex_cli": codex, "gemini_cli": gemini},
    )
    _fake_tools(monkeypatch, [
        {"id": "codex_cli", "name": "Codex CLI", "detected": True},
        {"id": "gemini_cli", "name": "Gemini CLI", "detected": False},
        {"id": "claude_desktop", "name": "Claude Desktop", "detected": True},
    ])

    out = doctor.install_persona_all()
    assert {r["client_id"] for r in out} == {"codex_cli"}
    text = codex.read_text()
    assert PERSONA_BEGIN in text and PERSONA_END in text
    assert "Working with Tom Hartmann" in text
    assert "Postgres over MySQL" in text
    assert not gemini.exists(), "an undetected client must not be written to"

    # Idempotent: a second pass changes nothing.
    again = doctor.install_persona_all()
    assert all(r["action"] == "unchanged" for r in again)


def test_persona_delivery_is_skipped_when_there_is_nothing_to_say(
    blank, tmp_path, monkeypatch
):
    """A fresh install has no profile and no canon. Writing the bare framing
    paragraph into five files would be noise with a maintenance cost."""
    import memee.agent_instructions as ai
    from memee import doctor

    codex = tmp_path / ".codex" / "AGENTS.md"
    monkeypatch.setattr(ai, "instruction_targets", lambda: {"codex_cli": codex})
    _fake_tools(monkeypatch, [
        {"id": "codex_cli", "name": "Codex CLI", "detected": True},
    ])

    assert doctor.install_persona_all() == []
    assert not codex.exists()


def test_dry_run_reports_without_writing(primed, tmp_path, monkeypatch):
    import memee.agent_instructions as ai
    from memee import doctor

    codex = tmp_path / ".codex" / "AGENTS.md"
    monkeypatch.setattr(ai, "instruction_targets", lambda: {"codex_cli": codex})
    _fake_tools(monkeypatch, [
        {"id": "codex_cli", "name": "Codex CLI", "detected": True},
    ])

    out = doctor.install_persona_all(dry_run=True)
    assert out and all(r["wrote"] is False for r in out)
    assert not codex.exists()


def test_persona_reaches_a_local_harness_and_reports_the_mcp_only_ones(
    primed, monkeypatch
):
    import memee.agent_instructions as ai
    from memee import doctor

    monkeypatch.setattr(ai, "instruction_targets", dict)
    _fake_tools(monkeypatch, [])

    home = Path.home()
    cfg = home / ".osaurus" / "config" / "default-agent.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({
        "defaultModel": "omlx/Qwen", "systemPrompt": "Be helpful.",
    }))
    (home / ".ollama").mkdir()

    rows = {r["client_id"]: r for r in doctor.install_persona_all()}
    assert set(rows) == {"osaurus", "ollama"}

    # Osaurus: written into the default agent's systemPrompt, user text kept.
    assert rows["osaurus"]["wrote"] is True
    prompt = json.loads(cfg.read_text())["systemPrompt"]
    assert prompt.startswith("Be helpful.")
    assert "Working with Tom Hartmann" in prompt

    # Ollama: nothing written, and the receipt says where the persona lives.
    assert rows["ollama"]["action"] == "mcp-only"
    assert rows["ollama"]["wrote"] is False
    assert "Modelfile" in rows["ollama"]["note"]
    assert list((home / ".ollama").iterdir()) == []


def test_doctor_fix_wires_the_persona_in(primed, tmp_path, monkeypatch):
    """``memee doctor --fix`` is the one command a new user runs."""
    import memee.agent_instructions as ai
    from memee import doctor

    codex = tmp_path / ".codex" / "AGENTS.md"
    monkeypatch.setattr(ai, "instruction_targets", lambda: {"codex_cli": codex})
    _fake_tools(monkeypatch, [
        {"id": "codex_cli", "name": "Codex CLI", "detected": True,
         "configured": True, "can_auto_fix": False, "supports_hooks": False,
         "hooks_configured": False, "config_path": str(tmp_path / "cfg.json")},
    ])

    results = doctor.run_doctor(auto_fix=True, install_hooks=False)
    assert results.get("persona"), "doctor --fix must deliver the persona"
    text = codex.read_text()
    assert "Working with Tom Hartmann" in text   # persona
    assert "get_briefing" in text                # …alongside the protocol


def test_doctor_reports_local_runners_even_without_fix(blank, monkeypatch):
    """A plain ``memee doctor`` must still say where a local model's persona
    comes from — an MCP-only harness has a path, just not a file."""
    from memee import doctor

    _fake_tools(monkeypatch, [])
    home = Path.home()
    (home / ".omlx").mkdir(parents=True)

    results = doctor.run_doctor(auto_fix=False, install_hooks=False)
    rows = {h["id"]: h for h in results["local_harnesses"]}
    assert rows["omlx"]["detected"] and rows["omlx"]["kind"] == "mcp_only"
    assert not rows["osaurus"]["detected"]
    assert "memee://persona" in rows["omlx"]["note"]


def test_doctor_report_renders_the_new_sections(blank, monkeypatch, capsys):
    from memee import doctor

    _fake_tools(monkeypatch, [])
    (Path.home() / ".omlx").mkdir(parents=True)

    results = doctor.run_doctor(auto_fix=False, install_hooks=False)
    results["persona"] = [
        {"client_id": "codex_cli", "name": "Codex CLI", "action": "appended",
         "wrote": True, "path": "/tmp/AGENTS.md"},
        {"client_id": "omlx", "name": "oMLX", "action": "mcp-only",
         "wrote": False, "path": "", "note": "read memee://persona"},
    ]
    doctor.print_doctor_report(results)
    out = capsys.readouterr().out
    assert "Local model runners" in out
    assert "Persona (so they know WHO you are)" in out
    assert "memee://persona" in out


# ── memee inject --persona ──────────────────────────────────────────────


def test_inject_persona_writes_identity_into_claudemd(primed, tmp_path):
    from memee.engine.briefing import inject_claudemd

    project = tmp_path / "proj"
    project.mkdir()

    plain = inject_claudemd(str(project), session=primed)
    assert "Working with Tom Hartmann" not in Path(plain["path"]).read_text()

    result = inject_claudemd(str(project), session=primed, include_persona=True)
    text = Path(result["path"]).read_text()
    assert "## Organizational Knowledge (auto-generated by Memee)" in text
    assert "Working with Tom Hartmann" in text
    assert "Postgres over MySQL" in text


def test_inject_persona_stays_idempotent_and_keeps_user_prose(primed, tmp_path):
    from memee.engine.briefing import inject_claudemd

    project = tmp_path / "proj"
    (project / ".claude").mkdir(parents=True)
    claude_md = project / ".claude" / "CLAUDE.md"
    claude_md.write_text("# Project rules\n\nNever push to main.\n")

    for _ in range(3):
        inject_claudemd(str(project), session=primed, include_persona=True)

    text = claude_md.read_text()
    assert text.count("## Organizational Knowledge (auto-generated by Memee)") == 1
    assert text.count("# Working with Tom Hartmann") == 1
    assert "Never push to main." in text

    # Turning the flag back off drops the persona but keeps one section.
    inject_claudemd(str(project), session=primed, include_persona=False)
    text = claude_md.read_text()
    assert "Working with Tom Hartmann" not in text
    assert text.count("## Organizational Knowledge (auto-generated by Memee)") == 1
    assert "Never push to main." in text


def test_inject_persona_withholds_the_personal_realm(primed, tmp_path):
    from memee.engine.briefing import inject_claudemd

    primed.add(Memory(
        type=MemoryType.PATTERN.value,
        title="My family dumpling recipe, kept private",
        content="Grandmother's dumplings.",
        tags=["home"],
        maturity=MaturityLevel.CANON.value,
        confidence_score=0.99,
        validation_count=20,
        project_count=9,
        realm="personal",
    ))
    primed.commit()

    project = tmp_path / "proj"
    project.mkdir()
    result = inject_claudemd(str(project), session=primed, include_persona=True)
    assert "dumpling" not in Path(result["path"]).read_text()


def test_inject_cli_flag(primed, tmp_path, monkeypatch):
    from click.testing import CliRunner

    from memee.cli import cli

    project = tmp_path / "proj"
    project.mkdir()
    runner = CliRunner()
    res = runner.invoke(cli, ["inject", "--project", str(project), "--persona"])
    assert res.exit_code == 0, res.output
    text = (project / ".claude" / "CLAUDE.md").read_text()
    assert "Working with Tom Hartmann" in text
