"""Standing "use Memee" instructions **and the persona** for agents that have
no hook system.

Claude Code auto-briefs and auto-learns through its hooks. Every other client
(Codex, Cursor, Gemini, a local model in Osaurus, …) only has Memee's MCP tools
*available* — the model calls them únicaly when told to. The single
highest-leverage thing for "agents actually use the memory" is therefore a
standing instruction in the file each client reads at startup (Codex
``AGENTS.md``, and friends).

Two managed blocks live in that file, each with its own marker pair so they can
be refreshed independently and coexist:

``<!-- memee:begin … -->``          the protocol — *how* to use the MCP tools.
``<!-- memee-persona:begin … -->``  the persona — *who the user is*, so a fresh
                                    agent behaves like it already knows them.

This module owns:
  * the canonical instruction text,
  * a SAFE writer that upserts either block — it creates the file if absent,
    replaces only what sits between the markers on re-run, and never touches a
    single byte of the user's own prose outside them, and
  * the registry of local harnesses (Osaurus, oMLX, Ollama) whose instruction
    surface is a JSON *field* rather than a markdown file — or which have no
    file surface at all, in which case ``memee://persona`` over MCP is the path
    and doctor says so instead of guessing a path.

The pure writers here never talk to the database. ``render_persona`` is the one
DB-touching convenience, kept thin and lazily imported; ``doctor`` decides when
to call any of it.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Callable

BEGIN = "<!-- memee:begin (managed by `memee doctor` — edit outside these markers) -->"
END = "<!-- memee:end -->"

PERSONA_BEGIN = (
    "<!-- memee-persona:begin (managed by `memee doctor` — edit outside these "
    "markers) -->"
)
PERSONA_END = "<!-- memee-persona:end -->"

# An instruction file is read on EVERY turn, so the persona that lands in one
# has to be far cheaper than the ~2000-token standalone export. 800 tokens buys
# identity + operating principles + the top handful of canon lines.
PERSONA_INSTRUCTION_TOKEN_BUDGET = 800

BACKUP_SUFFIX = ".bak-memee"


def instruction_body() -> str:
    """The canonical standing instructions, client-neutral (no leading/trailing
    markers). Kept terse — a wall of text gets ignored."""
    return (
        "## Memee — shared memory across your agents\n\n"
        "You have a `memee` MCP server: my long-term memory, shared with my "
        "other AI tools. Treat it as required, not optional.\n\n"
        "- **Start of any non-trivial task** → call `get_briefing` with a "
        "one-line description to pull in relevant patterns, decisions, warnings.\n"
        "- **Any question about me, my preferences, my projects, or past "
        "decisions** → call `memory_search` / `profile_get` before answering. "
        "If the lookup is empty, say so plainly — never guess.\n"
        "- **When you learn something durable** (a decision made, a correction "
        "I gave, a reusable fact) → record it: `decision_record` for decisions, "
        "`antipattern_record` for a mistake to avoid, `memory_record` for a "
        "pattern/fact (add the project name if it has one), `profile_set` for a "
        "fact about me. Not a log of the change just made: the repository "
        "keeps that.\n"
        "- **When you act on a memory the briefing gave you**, cite it inline as "
        "`[mem:xxxxxxxx]` (the id shown beside it). That is how Memee learns "
        "which memories are useful — cited ones gain confidence, ignored ones "
        "fade.\n\n"
        "Memory only knows what's been recorded. Write it once here and every "
        "one of my agents knows it too."
    )


def managed_block() -> str:
    """The full marker-fenced block written into an instruction file."""
    return f"{BEGIN}\n{instruction_body()}\n{END}\n"


def persona_block(persona_text: str) -> str:
    """The persona, marker-fenced, ready to drop into an instruction file."""
    return f"{PERSONA_BEGIN}\n{persona_text.strip()}\n{PERSONA_END}\n"


# ── Persona rendering (the one DB-touching helper) ──


def persona_is_empty(persona_text: str) -> bool:
    """True when the persona has a header but nothing to actually say.

    A brand-new install has no profile facts and no canon, so ``build_persona``
    returns the framing paragraph and a footer. Writing that into every agent's
    instruction file would be noise with a maintenance cost, so doctor skips it
    until there is at least one real section.
    """
    text = persona_text or ""
    if any(h in text for h in ("## Who they are", "## What they know")):
        return False
    # "How they work" is always rendered — as one "nothing yet" line when no
    # principle qualifies — so it counts only when it lists something.
    if "## How they work" in text:
        section = text.split("## How they work", 1)[1].split("\n## ", 1)[0]
        return not any(ln.startswith("- ") for ln in section.splitlines())
    return True


def render_persona(
    session=None,
    *,
    token_budget: int | None = None,
    include_personal: bool = False,
    project_path: str | None = None,
) -> str:
    """``build_persona`` at the instruction-file budget, opening a session if
    the caller has none. Never bypasses persona's brain/realm/redaction
    scoping — it just calls it.

    ``project_path`` defaults to ``None``: this writes ONE global instruction
    file that every future session reads regardless of project, so it is
    built as the *global* persona — only memories that apply across projects
    (``engine.scope``). It used to default to the cwd as a stand-in for that
    filter, which put whichever project doctor ran in into every other
    project's instructions. Pass a path only for a file that belongs to one
    project.
    """
    from memee.engine.persona import build_persona

    budget = token_budget or PERSONA_INSTRUCTION_TOKEN_BUDGET

    if session is not None:
        return build_persona(
            session, include_personal=include_personal, token_budget=budget,
            project_path=project_path,
        )

    from memee.storage.database import get_session, init_db

    own = get_session(init_db())
    try:
        return build_persona(
            own, include_personal=include_personal, token_budget=budget,
            project_path=project_path,
        )
    finally:
        own.close()


# ── The marker-fenced writer ──


def _upsert_text(existing: str, block: str, begin: str, end: str) -> tuple[str, str]:
    """Pure core: return ``(new_text, action)`` or raise ``ValueError`` on
    malformed markers.

    Contract:
      * empty input → just the block ("created").
      * markers present, well-formed → replace only what's between them.
      * markers absent → append the block after the existing content.
    """
    n_begin = existing.count(begin)
    n_end = existing.count(end)
    well_formed = (
        n_begin == 1 and n_end == 1 and existing.index(begin) < existing.index(end)
    )
    if not existing.strip():
        return block, "created"
    if well_formed:
        pre, _, rest = existing.partition(begin)
        _, _, post = rest.partition(end)
        return pre + block.rstrip("\n") + post, "updated"
    if n_begin or n_end:
        # Malformed markers (a dangling BEGIN with no END, duplicates, or END
        # before BEGIN — usually a hand-edit that deleted one line). Partition-
        # replacing here would swallow the user's own prose sitting between the
        # stray marker and the block. Refuse and leave the file untouched so the
        # user can fix the marker; never guess where the managed region ends.
        raise ValueError("malformed memee markers — fix them and rerun")
    sep = "" if existing.endswith("\n") else "\n"
    return existing + sep + "\n" + block, "appended"


def _upsert_marked_block(
    path: Path,
    block: str,
    begin: str,
    end: str,
    *,
    dry_run: bool = False,
) -> dict:
    """Add or refresh one marker-fenced block in ``path``, preserving all else.

    Returns ``{"path", "action", "wrote"}`` where action is
    ``created`` / ``updated`` / ``appended`` / ``unchanged``.
    """
    path = Path(path)
    existing = ""
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8")
        except OSError as exc:
            return {"path": str(path), "action": f"error: {exc}", "wrote": False}

    try:
        new_text, action = _upsert_text(existing, block, begin, end)
    except ValueError as exc:
        return {"path": str(path), "action": f"error: {exc}", "wrote": False}

    if new_text == existing:
        return {"path": str(path), "action": "unchanged", "wrote": False}
    if dry_run:
        return {"path": str(path), "action": action, "wrote": False}

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".memee-tmp")
        tmp.write_text(new_text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        return {"path": str(path), "action": f"error: {exc}", "wrote": False}
    return {"path": str(path), "action": action, "wrote": True}


def upsert_instruction_file(path: Path, *, dry_run: bool = False) -> dict:
    """Add or refresh Memee's standing-instructions block in ``path``."""
    return _upsert_marked_block(
        Path(path), managed_block(), BEGIN, END, dry_run=dry_run,
    )


def upsert_persona_file(
    path: Path, persona_text: str, *, dry_run: bool = False
) -> dict:
    """Add or refresh Memee's PERSONA block in ``path``.

    Independent of the instructions block: distinct markers, so a file can hold
    both and each refreshes without disturbing the other.
    """
    return _upsert_marked_block(
        Path(path),
        persona_block(persona_text),
        PERSONA_BEGIN,
        PERSONA_END,
        dry_run=dry_run,
    )


# ── JSON-field writer (local harnesses keep their prompt inside a config) ──


def _backup_once(path: Path) -> str | None:
    """Copy ``path`` to ``<path>.bak-memee`` unless that backup already exists.

    Create-once on purpose: the backup is meant to be the *pre-Memee* original.
    """
    if not path.exists():
        return None
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    if backup.exists():
        return str(backup)
    try:
        shutil.copy2(path, backup)
    except OSError:
        return None
    return str(backup)


def upsert_json_prompt_field(
    path: Path,
    block: str,
    *,
    field: str = "systemPrompt",
    begin: str,
    end: str,
    dry_run: bool = False,
) -> dict:
    """Upsert a marker-fenced block into a *string field* of a JSON config.

    Osaurus (and harnesses shaped like it) keep the system prompt as a JSON
    string rather than a markdown file. The marker discipline is identical —
    the user's own prompt text on either side of the markers survives untouched
    — only the container differs.

    Refuses to write when the file is not a JSON object, when it will not parse
    (rewriting it would destroy it), or when ``field`` holds a non-string.
    """
    path = Path(path)
    if not path.exists():
        # Never *create* a harness config from scratch: the schema is the
        # harness's, and a file with only ``systemPrompt`` in it may well be
        # read as "everything else was reset to nothing".
        return {
            "path": str(path),
            "action": "error: config not found — start the harness once, then rerun",
            "wrote": False,
            "backup_path": None,
        }
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {"path": str(path), "action": f"error: {exc}", "wrote": False,
                "backup_path": None}
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return {
            "path": str(path),
            "action": f"error: {path.name} is not valid JSON — fix it, then rerun",
            "wrote": False,
            "backup_path": None,
        }
    if not isinstance(data, dict):
        return {
            "path": str(path),
            "action": f"error: {path.name} is not a JSON object",
            "wrote": False,
            "backup_path": None,
        }

    current = data.get(field, "")
    if current is None:
        current = ""
    if not isinstance(current, str):
        return {
            "path": str(path),
            "action": f"error: {field} is not a string — refusing to overwrite it",
            "wrote": False,
            "backup_path": None,
        }

    try:
        new_value, action = _upsert_text(current, block, begin, end)
    except ValueError as exc:
        return {"path": str(path), "action": f"error: {exc}", "wrote": False,
                "backup_path": None}

    if new_value == current:
        return {"path": str(path), "action": "unchanged", "wrote": False,
                "backup_path": None}
    if dry_run:
        return {"path": str(path), "action": action, "wrote": False,
                "backup_path": None}

    backup = _backup_once(path)
    data[field] = new_value
    try:
        tmp = path.with_name(path.name + ".memee-tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        return {"path": str(path), "action": f"error: {exc}", "wrote": False,
                "backup_path": backup}
    return {"path": str(path), "action": action, "wrote": True,
            "backup_path": backup}


# Which clients read a standing-instructions file we can safely write. Keyed by
# the doctor tool/client id; ``path`` is resolved at call time. Claude Code is
# deliberately absent — its hooks already brief and learn, and its CLAUDE.md is
# user/project prose we don't want to touch. Extend as other clients' files are
# confirmed.
def instruction_targets() -> dict[str, Path]:
    home = Path.home()
    return {
        # Codex reads AGENTS.md as standing instructions.
        "codex_cli": home / ".codex" / "AGENTS.md",
        # Gemini CLI reads GEMINI.md context files (global at ~/.gemini).
        "gemini_cli": home / ".gemini" / "GEMINI.md",
        # Windsurf's global rules file (Cascade reads it on every session).
        "windsurf": home / ".codeium" / "windsurf" / "memory" / "global_rules.md",
        # Claude Code already briefs+learns via hooks, but a global CLAUDE.md
        # line also tells it to CONSULT/record mid-task, which hooks don't force.
        "claude_code": home / ".claude" / "CLAUDE.md",
    }


def install_for_client(client_id: str, *, dry_run: bool = False) -> dict | None:
    """Upsert instructions for one client, or None if it has no known file."""
    target = instruction_targets().get(client_id)
    if target is None:
        return None
    result = upsert_instruction_file(target, dry_run=dry_run)
    result["client_id"] = client_id
    return result


def install_persona_for_client(
    client_id: str, persona_text: str, *, dry_run: bool = False
) -> dict | None:
    """Upsert the persona block for one client, or None if it has no file."""
    target = instruction_targets().get(client_id)
    if target is None:
        return None
    result = upsert_persona_file(target, persona_text, dry_run=dry_run)
    result["client_id"] = client_id
    return result


# ── Local model harnesses (Osaurus, oMLX, Ollama) ──
#
# A local runner is exactly the case the persona was built for: a fresh model
# on your own box that knows nothing about you. Three kinds of surface exist,
# and we only write to the first:
#
#   "json_prompt" — the harness keeps a system prompt in a JSON config field.
#                   Marker-fenced upsert into that string; user prose survives.
#   "mcp_only"    — no file we can safely author. The harness pulls the persona
#                   over MCP instead (``memee://persona``), and doctor prints
#                   how. Guessing a path here would write into a schema we do
#                   not own; a clear message is worth more than a wrong file.
#
# Paths are callables so a changed $HOME (tests, containers) is picked up for
# free — no import-time freezing to monkeypatch around.

LOCAL_HARNESSES: list[dict] = [
    {
        "id": "osaurus",
        "name": "Osaurus",
        "kind": "json_prompt",
        # Verified on macOS (2026-09): ``~/.osaurus/config/default-agent.json``
        # holds ``{"defaultModel", "disableTools", "systemPrompt"}`` — the
        # prompt every chat starts from when no custom agent is selected. The
        # per-agent files under ``~/.osaurus/agents/*.json`` have the same
        # field, but those are the user's own specialists: doctor writes the
        # DEFAULT only, never someone's hand-tuned agent.
        "detect_path": lambda: Path.home() / ".osaurus",
        "config_path": lambda: (
            Path.home() / ".osaurus" / "config" / "default-agent.json"
        ),
        "field": "systemPrompt",
        "note": (
            "persona written into the default agent's systemPrompt; custom "
            "agents under ~/.osaurus/agents/ are left alone"
        ),
    },
    {
        "id": "omlx",
        "name": "oMLX",
        "kind": "mcp_only",
        # oMLX is an OpenAI-compatible *model server*, not an agent harness: it
        # has no persistent system prompt of its own (the caller sends one per
        # request). ``settings.json`` does carry ``mcp.config_path`` — an MCP
        # config Memee could appear in — but that file's schema is oMLX's and
        # it is unset here, so doctor points rather than invents.
        "detect_path": lambda: Path.home() / ".omlx",
        "note": (
            "no per-session system-prompt file (prompts are per-request). "
            "Point oMLX's mcp.config_path at a config including `memee serve`, "
            "then read the `memee://persona` resource; or paste "
            "`memee persona export` into the client that calls oMLX."
        ),
    },
    {
        "id": "ollama",
        "name": "Ollama",
        "kind": "mcp_only",
        # Ollama's system prompt lives in a per-model Modelfile; there is no
        # global instruction file to own, and rewriting a Modelfile would mean
        # re-creating the model. MCP (or `memee persona export`) is the path.
        "detect_path": lambda: Path.home() / ".ollama",
        "note": (
            "system prompts live per-model in a Modelfile — no global file to "
            "manage. Use an MCP-capable front-end and read `memee://persona`, "
            "or bake `memee persona export` into your Modelfile's SYSTEM block."
        ),
    },
]


def _harness(harness_id: str) -> dict | None:
    return next((h for h in LOCAL_HARNESSES if h["id"] == harness_id), None)


def _call(spec: dict, key: str):
    fn: Callable | None = spec.get(key)
    return fn() if callable(fn) else None


def detect_local_harnesses() -> list[dict]:
    """One row per local harness: detected, writable, and what to do about it.

    Row shape mirrors ``doctor_clients.detect_clients`` closely enough for the
    report layer: ``id`` / ``name`` / ``detected`` / ``kind`` / ``config_path``
    / ``can_auto_fix`` / ``note``.
    """
    rows: list[dict] = []
    for spec in LOCAL_HARNESSES:
        detect = _call(spec, "detect_path")
        detected = bool(detect and detect.exists())
        config = _call(spec, "config_path")
        rows.append({
            "id": spec["id"],
            "name": spec["name"],
            "kind": spec["kind"],
            "detected": detected,
            "config_path": str(config) if config else "",
            "config_exists": bool(config and config.exists()),
            "can_auto_fix": bool(
                detected
                and spec["kind"] == "json_prompt"
                and config
                and config.exists()
            ),
            "note": spec.get("note", ""),
        })
    return rows


def install_persona_for_harness(
    harness_id: str, persona_text: str, *, dry_run: bool = False
) -> dict | None:
    """Deliver the persona to one local harness.

    Returns None for an unknown harness. For an ``mcp_only`` harness the result
    reports ``action="mcp-only"`` with the note — a receipt that says "nothing
    was written, and here is why" rather than a silent skip.
    """
    spec = _harness(harness_id)
    if spec is None:
        return None
    if spec["kind"] != "json_prompt":
        return {
            "client_id": harness_id,
            "name": spec["name"],
            "path": "",
            "action": "mcp-only",
            "wrote": False,
            "note": spec.get("note", ""),
        }
    config = _call(spec, "config_path")
    result = upsert_json_prompt_field(
        config,
        persona_block(persona_text),
        field=spec.get("field", "systemPrompt"),
        begin=PERSONA_BEGIN,
        end=PERSONA_END,
        dry_run=dry_run,
    )
    result["client_id"] = harness_id
    result["name"] = spec["name"]
    result["note"] = spec.get("note", "")
    return result


def install_instructions_for_harness(
    harness_id: str, *, dry_run: bool = False
) -> dict | None:
    """The "use Memee" protocol block for a local harness that has a file."""
    spec = _harness(harness_id)
    if spec is None or spec["kind"] != "json_prompt":
        return None
    config = _call(spec, "config_path")
    result = upsert_json_prompt_field(
        config,
        managed_block(),
        field=spec.get("field", "systemPrompt"),
        begin=BEGIN,
        end=END,
        dry_run=dry_run,
    )
    result["client_id"] = harness_id
    result["name"] = spec["name"]
    return result
