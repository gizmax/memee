"""Standing "use Memee" instructions — the writer that makes hookless clients
actually USE the memory (Codex AGENTS.md, …).

The guarantees under test: the block is created / appended / refreshed
idempotently, and the user's own prose is never touched.
"""

from __future__ import annotations

from pathlib import Path

from memee.agent_instructions import (
    BEGIN,
    END,
    upsert_instruction_file,
)


def test_creates_file_with_just_the_block(tmp_path):
    f = tmp_path / "AGENTS.md"
    r = upsert_instruction_file(f)
    assert r["action"] == "created" and r["wrote"] is True
    text = f.read_text()
    assert BEGIN in text and END in text
    assert "get_briefing" in text and "memory_search" in text


def test_is_idempotent(tmp_path):
    f = tmp_path / "AGENTS.md"
    upsert_instruction_file(f)
    r = upsert_instruction_file(f)
    assert r["action"] == "unchanged" and r["wrote"] is False


def test_appends_after_user_prose_and_keeps_it(tmp_path):
    f = tmp_path / "AGENTS.md"
    f.write_text("# My house rules\nAlways be terse.\n")
    r = upsert_instruction_file(f)
    assert r["action"] == "appended"
    text = f.read_text()
    assert "# My house rules" in text and "Always be terse." in text
    assert text.count(BEGIN) == 1 and text.count(END) == 1


def test_refreshes_block_in_place_without_touching_prose(tmp_path):
    f = tmp_path / "AGENTS.md"
    # user prose on BOTH sides of a stale block
    stale = f"before prose\n\n{BEGIN}\nOLD STUFF\n{END}\n\nafter prose\n"
    f.write_text(stale)
    r = upsert_instruction_file(f)
    assert r["action"] == "updated" and r["wrote"] is True
    text = f.read_text()
    assert "before prose" in text and "after prose" in text
    assert "OLD STUFF" not in text            # stale block replaced
    assert "get_briefing" in text             # with the current one
    assert text.count(BEGIN) == 1             # still exactly one block


def test_dry_run_reports_but_writes_nothing(tmp_path):
    f = tmp_path / "AGENTS.md"
    r = upsert_instruction_file(f, dry_run=True)
    assert r["action"] == "created" and r["wrote"] is False
    assert not f.exists()


def test_doctor_installs_for_detected_codex(tmp_path, monkeypatch):
    """install_agent_instructions_all writes only for detected clients that
    have a known instruction file."""
    import memee.agent_instructions as ai
    from memee import doctor

    target = tmp_path / ".codex" / "AGENTS.md"
    monkeypatch.setattr(ai, "instruction_targets", lambda: {"codex_cli": target})
    monkeypatch.setattr(
        doctor, "detect_ai_tools",
        lambda: [
            {"id": "codex_cli", "name": "Codex CLI", "detected": True},
            {"id": "claude_desktop", "name": "Claude Desktop", "detected": True},
            {"id": "gemini_cli", "name": "Gemini CLI", "detected": False},
        ],
    )
    out = doctor.install_agent_instructions_all()
    ids = {r["client_id"] for r in out}
    assert ids == {"codex_cli"}               # only the one with a target + detected
    assert target.exists() and BEGIN in target.read_text()


def test_malformed_marker_refuses_without_eating_prose(tmp_path):
    """A dangling BEGIN (no END) plus the user's own prose must not be
    partition-swallowed on a later run — refuse and leave the file untouched
    (loop iter 7, agent T)."""
    f = tmp_path / "AGENTS.md"
    original = f"{BEGIN}\nhalf a block, END line deleted by hand\n\nIMPORTANT USER DATA\n"
    f.write_text(original, encoding="utf-8")

    r1 = upsert_instruction_file(f)
    assert not r1["wrote"], "should refuse to write over a malformed marker"
    assert "malformed" in r1["action"]
    assert f.read_text(encoding="utf-8") == original, "user prose was altered"

    # Idempotent refusal — a second run also leaves it exactly as-is.
    r2 = upsert_instruction_file(f)
    assert not r2["wrote"]
    assert "IMPORTANT USER DATA" in f.read_text(encoding="utf-8")


# ── Persona delivery ("the persona delivers itself") ────────────────────
#
# The instructions block teaches an agent HOW to use the memory. The persona
# block tells it WHO the user is. They share the writer and the marker
# discipline, and they must be able to live in one file without either one
# disturbing the other. ``$HOME`` is already redirected at a tmp path by the
# autouse ``_isolate_home`` fixture, so the harness paths below are fake.

import json

import pytest

from memee.agent_instructions import (
    PERSONA_BEGIN,
    PERSONA_END,
    PERSONA_INSTRUCTION_TOKEN_BUDGET,
    detect_local_harnesses,
    install_instructions_for_harness,
    install_persona_for_harness,
    persona_block,
    persona_is_empty,
    render_persona,
    upsert_json_prompt_field,
    upsert_persona_file,
)

PERSONA = "# Working with Tom\n\n## Who they are\n- **name:** Tom\n"


def test_persona_block_is_written_and_refreshed_in_place(tmp_path):
    f = tmp_path / "AGENTS.md"
    r = upsert_persona_file(f, PERSONA)
    assert r["action"] == "created" and r["wrote"] is True
    assert PERSONA_BEGIN in f.read_text() and "Working with Tom" in f.read_text()

    # Same persona → no write at all.
    assert upsert_persona_file(f, PERSONA)["action"] == "unchanged"

    # Changed persona → replaced in place, exactly one block.
    r2 = upsert_persona_file(f, "# Working with Tomas\n\n## Who they are\n- x\n")
    assert r2["action"] == "updated"
    text = f.read_text()
    assert "Working with Tomas" in text and "Working with Tom\n" not in text
    assert text.count(PERSONA_BEGIN) == 1 and text.count(PERSONA_END) == 1


def test_both_blocks_coexist_and_refresh_independently(tmp_path):
    f = tmp_path / "AGENTS.md"
    f.write_text("# House rules\nBe terse.\n")
    upsert_instruction_file(f)
    upsert_persona_file(f, PERSONA)
    text = f.read_text()
    assert "# House rules" in text and "Be terse." in text
    assert text.count(BEGIN) == 1 and text.count(END) == 1
    assert text.count(PERSONA_BEGIN) == 1 and text.count(PERSONA_END) == 1

    # Refreshing the persona leaves the instructions block intact.
    upsert_persona_file(f, "# Working with Tomas\n\n## Who they are\n- x\n")
    after = f.read_text()
    assert "get_briefing" in after                   # instructions survived
    assert after.count(BEGIN) == 1
    assert "Working with Tomas" in after
    # …and refreshing the instructions leaves the persona alone.
    upsert_instruction_file(f)
    assert "Working with Tomas" in f.read_text()
    assert "# House rules" in f.read_text()


def test_persona_marker_does_not_collide_with_the_instruction_marker():
    """The two marker pairs must not be substrings of one another, or a
    refresh of one would partition the other's block."""
    assert BEGIN not in PERSONA_BEGIN and PERSONA_BEGIN not in BEGIN
    assert END not in PERSONA_END and PERSONA_END not in END


def test_persona_is_empty_detects_a_persona_with_nothing_to_say():
    assert persona_is_empty("# Working with the user\n\nframing only\n")
    assert not persona_is_empty(PERSONA)


# ── JSON-field surface (Osaurus-shaped harnesses) ───────────────────────


def _osaurus_config(root, prompt="You are a helpful local model."):
    cfg = Path(root) / "config" / "default-agent.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({
        "defaultModel": "omlx/Qwen",
        "disableTools": False,
        "systemPrompt": prompt,
    }, indent=2))
    return cfg


def test_json_prompt_field_upsert_keeps_the_users_own_prompt(tmp_path):
    cfg = _osaurus_config(tmp_path)
    r = upsert_json_prompt_field(
        cfg, persona_block(PERSONA), field="systemPrompt",
        begin=PERSONA_BEGIN, end=PERSONA_END,
    )
    assert r["action"] == "appended" and r["wrote"] is True
    data = json.loads(cfg.read_text())
    assert data["defaultModel"] == "omlx/Qwen"        # sibling keys intact
    assert data["systemPrompt"].startswith("You are a helpful local model.")
    assert PERSONA_BEGIN in data["systemPrompt"]

    # Idempotent, and a backup of the pre-Memee original exists.
    assert upsert_json_prompt_field(
        cfg, persona_block(PERSONA), field="systemPrompt",
        begin=PERSONA_BEGIN, end=PERSONA_END,
    )["action"] == "unchanged"
    assert (cfg.parent / "default-agent.json.bak-memee").exists()


def test_json_prompt_field_refuses_a_missing_or_broken_config(tmp_path):
    missing = tmp_path / "nope.json"
    r = upsert_json_prompt_field(
        missing, persona_block(PERSONA), begin=PERSONA_BEGIN, end=PERSONA_END,
    )
    assert not r["wrote"] and "not found" in r["action"]
    assert not missing.exists()

    broken = tmp_path / "broken.json"
    broken.write_text("{not json,,,")
    r2 = upsert_json_prompt_field(
        broken, persona_block(PERSONA), begin=PERSONA_BEGIN, end=PERSONA_END,
    )
    assert not r2["wrote"] and "not valid JSON" in r2["action"]
    assert broken.read_text() == "{not json,,,"

    weird = tmp_path / "weird.json"
    weird.write_text(json.dumps({"systemPrompt": {"nested": True}}))
    r3 = upsert_json_prompt_field(
        weird, persona_block(PERSONA), begin=PERSONA_BEGIN, end=PERSONA_END,
    )
    assert not r3["wrote"] and "not a string" in r3["action"]


def test_dry_run_on_a_json_config_writes_nothing(tmp_path):
    cfg = _osaurus_config(tmp_path)
    before = cfg.read_text()
    r = upsert_json_prompt_field(
        cfg, persona_block(PERSONA), begin=PERSONA_BEGIN, end=PERSONA_END,
        dry_run=True,
    )
    assert r["action"] == "appended" and r["wrote"] is False
    assert cfg.read_text() == before
    assert not (cfg.parent / "default-agent.json.bak-memee").exists()


# ── Local harness registry ──────────────────────────────────────────────


def test_undetected_harnesses_are_reported_but_not_writable():
    rows = {r["id"]: r for r in detect_local_harnesses()}
    assert set(rows) == {"osaurus", "omlx", "ollama"}
    assert not any(r["detected"] for r in rows.values())
    assert not any(r["can_auto_fix"] for r in rows.values())


def test_osaurus_is_writable_only_once_its_config_exists():
    home = Path.home()
    (home / ".osaurus").mkdir(parents=True)
    row = {r["id"]: r for r in detect_local_harnesses()}["osaurus"]
    assert row["detected"] and not row["can_auto_fix"]   # dir but no config yet

    _osaurus_config(home / ".osaurus")
    row = {r["id"]: r for r in detect_local_harnesses()}["osaurus"]
    assert row["detected"] and row["can_auto_fix"]

    res = install_persona_for_harness("osaurus", PERSONA)
    assert res["wrote"] is True
    cfg = home / ".osaurus" / "config" / "default-agent.json"
    prompt = json.loads(cfg.read_text())["systemPrompt"]
    assert "Working with Tom" in prompt
    assert prompt.startswith("You are a helpful local model.")

    # The protocol block lands in the same field, independently.
    assert install_instructions_for_harness("osaurus")["wrote"] is True
    prompt = json.loads(cfg.read_text())["systemPrompt"]
    assert "get_briefing" in prompt and "Working with Tom" in prompt


def test_osaurus_never_touches_a_users_custom_agent():
    """Only the DEFAULT agent is managed; hand-tuned agents are the user's."""
    home = Path.home()
    _osaurus_config(home / ".osaurus")
    custom = home / ".osaurus" / "agents" / "coder.json"
    custom.parent.mkdir(parents=True, exist_ok=True)
    custom.write_text(json.dumps({"systemPrompt": "You are a skilled engineer."}))

    install_persona_for_harness("osaurus", PERSONA)
    assert json.loads(custom.read_text())["systemPrompt"] == (
        "You are a skilled engineer."
    )


@pytest.mark.parametrize("harness", ["omlx", "ollama"])
def test_mcp_only_harnesses_report_the_resource_instead_of_guessing_a_path(harness):
    home = Path.home()
    (home / f".{harness}").mkdir(parents=True)
    row = {r["id"]: r for r in detect_local_harnesses()}[harness]
    assert row["detected"] and row["kind"] == "mcp_only"
    assert not row["can_auto_fix"]

    res = install_persona_for_harness(harness, PERSONA)
    assert res["action"] == "mcp-only" and res["wrote"] is False
    assert "memee://persona" in res["note"] or "Modelfile" in res["note"]
    # Nothing at all was written into the harness's directory.
    assert list((home / f".{harness}").iterdir()) == []
    # …and there is no instructions writer for it either.
    assert install_instructions_for_harness(harness) is None


def test_unknown_harness_is_none():
    assert install_persona_for_harness("nope", PERSONA) is None


def test_render_persona_uses_the_instruction_file_budget(session, monkeypatch):
    seen = {}

    def fake_build(sess, *, include_personal=False, token_budget=None,
                   project_path=None):
        seen["budget"] = token_budget
        seen["project_path"] = project_path
        return PERSONA

    monkeypatch.setattr("memee.engine.persona.build_persona", fake_build)
    assert render_persona(session) == PERSONA
    assert seen["budget"] == PERSONA_INSTRUCTION_TOKEN_BUDGET
    # An instruction file is read every turn — it must cost less than the
    # standalone export's default budget.
    assert PERSONA_INSTRUCTION_TOKEN_BUDGET < 2000
    # One global instruction file: the global persona (cross-project scope
    # only, engine.scope), not whichever project doctor happened to run in.
    assert seen["project_path"] is None
