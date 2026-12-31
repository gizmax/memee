"""Anthropic Memory Tool adapter — contract conformance + DB mapping.

The strings asserted here are the ones the tool documentation specifies
(``The path {path} does not exist. Please provide a valid path.``,
``File created successfully at: {path}``, the 6-char right-aligned line
numbers, …). They are part of the contract with the model, not cosmetics:
Claude reads the tool_result text and decides what to do next from it.
"""

from __future__ import annotations

import pytest

from memee.adapters.cmam import memory_to_cmam_path
from memee.adapters.memory_tool import (
    MEMORY_ROOT,
    TOOL_DEFINITION,
    MemeeMemoryTool,
    is_error_result,
)
from memee.storage.models import AntiPattern, MaturityLevel, Memory, MemoryType


# ── fixtures ──


@pytest.fixture
def notes_root(tmp_path):
    return tmp_path / "memory-tool-notes"


@pytest.fixture
def tool(db_engine, tmp_path, notes_root):
    return MemeeMemoryTool(
        db_url=str(tmp_path / "test.db"), notes_root=notes_root
    )


def _add_memory(session, **kw) -> Memory:
    # ``tested`` by default, not ``canon``: validated and canon memories are
    # read-only through this tool (see ``_PROTECTED_MATURITY``), so a canon
    # default would mean every edit test asserted the guard instead of the
    # behaviour it names.
    memory = Memory(
        type=kw.pop("type", MemoryType.PATTERN.value),
        title=kw.pop("title", "Always pool database connections"),
        content=kw.pop("content", "Open one pool per process.\nReuse it everywhere."),
        tags=kw.pop("tags", ["database", "performance"]),
        maturity=kw.pop("maturity", MaturityLevel.TESTED.value),
        confidence_score=kw.pop("confidence_score", 0.9),
        **kw,
    )
    session.add(memory)
    session.commit()
    return memory


def _path_of(memory: Memory) -> str:
    return MEMORY_ROOT + memory_to_cmam_path(memory)


def _fresh(session):
    """Drop the fixture session's snapshot so the tool's commits are visible."""
    session.rollback()
    session.expire_all()


# ── view ──


def test_tool_definition_is_the_documented_entry():
    assert TOOL_DEFINITION == {"type": "memory_20250818", "name": "memory"}


def test_view_root_lists_the_tree(tool, session):
    memory = _add_memory(session)
    out = tool.handle({"command": "view", "path": "/memories"})

    assert out.startswith(
        "Here're the files and directories up to 2 levels deep in /memories, "
        "excluding hidden items and node_modules:"
    )
    assert "\t/memories\n" in out
    assert "\t/memories/notes" in out
    assert "\t/memories/canon/patterns" in out
    # The file itself sits 3 levels deep, beyond the documented 2-level listing.
    assert _path_of(memory) not in out


def test_view_root_on_empty_store_is_not_an_error(tool):
    out = tool.handle({"command": "view", "path": "/memories"})
    assert out.startswith("Here're the files and directories")
    assert not is_error_result(out)


def test_view_directory_lists_its_files(tool, session):
    memory = _add_memory(session)
    out = tool.view("/memories/canon/patterns")

    assert "Here're the files and directories up to 2 levels deep in /memories/canon/patterns" in out
    assert _path_of(memory) in out


def test_view_file_returns_numbered_lines(tool, session):
    memory = _add_memory(session)
    path = _path_of(memory)
    out = tool.view(path)

    assert out.startswith(f"Here's the content of {path} with line numbers:\n")
    assert "\n     1\t---" in out
    assert f"id: {memory.id}" in out
    assert "# Always pool database connections" in out
    assert "Open one pool per process." in out
    # 6-char right-aligned number + tab separator
    body = out.split("\n", 1)[1]
    assert body.splitlines()[0][:7] == "     1\t"


def test_view_range_slices_and_keeps_absolute_numbers(tool, session):
    memory = _add_memory(session)
    path = _path_of(memory)
    full = tool.view(path).split("\n")[1:]

    ranged = tool.view(path, view_range=[2, 3]).split("\n")[1:]
    assert ranged == full[1:3]

    to_end = tool.view(path, view_range=[2, -1]).split("\n")[1:]
    assert to_end == full[1:]


def test_view_range_out_of_bounds(tool, session):
    memory = _add_memory(session)
    out = tool.view(_path_of(memory), view_range=[900, 950])
    assert out.startswith("Error: Invalid `view_range` parameter:")
    assert is_error_result(out)


def test_view_missing_path_uses_documented_message(tool):
    out = tool.handle({"command": "view", "path": "/memories/nope.md"})
    assert out == "The path /memories/nope.md does not exist. Please provide a valid path."


def test_path_outside_memories_is_rejected(tool):
    assert tool.view("/etc/passwd").startswith("Error: Invalid path")
    assert "traversal" in tool.view("/memories/../../secrets.env")
    assert "traversal" in tool.view("/memories/%2e%2e/secrets.env")


# ── create → quality gate ──


PATTERN_FILE = (
    "---\n"
    "tags: [http, reliability]\n"
    "---\n"
    "# Always set a timeout on outbound HTTP calls\n"
    "\n"
    "A request without a timeout blocks the worker forever when the peer\n"
    "stalls. Set connect and read timeouts on every client at construction\n"
    "time, because a per-call override is always forgotten somewhere.\n"
)


def test_create_pattern_goes_through_the_gate(tool, session):
    out = tool.handle({
        "command": "create",
        "path": "/memories/canon/patterns/http-timeouts.md",
        "file_text": PATTERN_FILE,
    })
    assert out.startswith("File created successfully at: /memories/canon/patterns/")
    assert not is_error_result(out)

    _fresh(session)
    memory = session.query(Memory).one()
    assert memory.type == MemoryType.PATTERN.value
    assert memory.title == "Always set a timeout on outbound HTTP calls"
    assert memory.tags == ["http", "reliability"]
    assert "blocks the worker forever" in memory.content
    assert memory.source_type == "llm"
    assert memory.source_agent == "memory-tool"
    # The returned path is canonical (slug + id8), so the agent can view it back.
    assert out.endswith(_path_of(memory))
    assert tool.view(_path_of(memory)).startswith("Here's the content of")


def test_gate_rejection_is_an_error_string_not_an_exception(tool, session):
    out = tool.handle({
        "command": "create",
        "path": "/memories/canon/patterns/x.md",
        "file_text": "# Hi\n\nshort\n",
    })
    assert out.startswith("Error: the Memee quality gate rejected")
    assert is_error_result(out)
    # The reason is in the string — that is how the model learns to rewrite it.
    assert "Content must be at least 15 characters" in out
    _fresh(session)
    assert session.query(Memory).count() == 0


def test_create_hard_blocks_identity_material(tool, session):
    """The Memory Tool tree is an outbound delivery surface — identity-document
    material (SSN / national id) must be refused, like every other write surface
    (loop iter 6, agent Q). classify_sensitivity only tags it; it doesn't stop
    the write."""
    body = (
        "---\ntags: [hr, records]\n---\n"
        "# Employee onboarding record note\n\n"
        "WHY: keep the reference. WHEN: onboarding. The employee SSN is "
        "123-45-6789 and their rodné číslo is 780123/1234 for the file."
    )
    out = tool.handle({
        "command": "create",
        "path": "/memories/canon/lessons/employee-record.md",
        "file_text": body,
    })
    assert out.startswith("Error:")
    assert "identity-document or credential" in out
    _fresh(session)
    assert session.query(Memory).count() == 0, "identity material was stored"


def test_create_outside_a_writable_directory_explains_where_to_write(tool):
    out = tool.create("/memories/random/thing.md", PATTERN_FILE)
    assert out.startswith("Error: /memories/random/thing.md is not a writable location")
    assert "/memories/notes/" in out


def test_create_anti_pattern_requires_trigger_and_consequence(tool):
    out = tool.create(
        "/memories/warnings/critical/no-migrations-in-prod.md",
        "# Never run untested migrations in production\n\nThey take the site down.\n",
    )
    assert out.startswith("Error: an anti-pattern needs trigger and consequence")


def test_create_anti_pattern_writes_the_severity_from_the_directory(tool, session):
    out = tool.create(
        "/memories/warnings/critical/untested-migrations.md",
        "---\n"
        "tags: [database, deploy]\n"
        "trigger: shipping a migration that never ran against a prod-shaped dataset\n"
        "consequence: table lock, request timeouts, and a manual rollback under load\n"
        "---\n"
        "# Never run an untested migration in production\n"
        "\n"
        "Run it against a restored snapshot first; the lock behaviour only\n"
        "shows up at production row counts.\n",
    )
    assert out.startswith("File created successfully at: /memories/warnings/critical/")

    _fresh(session)
    memory = session.query(Memory).one()
    assert memory.type == MemoryType.ANTI_PATTERN.value
    ap = session.query(AntiPattern).one()
    assert ap.memory_id == memory.id
    assert ap.severity == "critical"
    assert "prod-shaped dataset" in ap.trigger
    # Front-matter metadata surfaces in the rendered header.
    assert "severity: critical" in tool.view(_path_of(memory))


def test_create_decision_records_the_decision_row(tool, session):
    out = tool.create(
        "/memories/decisions/queue-choice.md",
        "---\n"
        "tags: [infra]\n"
        "chosen: SQS\n"
        "over: Kafka, RabbitMQ\n"
        "---\n"
        "# Use SQS for the ingestion queue\n"
        "\n"
        "Ordering is not required and the ops budget does not cover a broker\n"
        "we would have to run ourselves.\n",
    )
    assert out.startswith("File created successfully at: /memories/decisions/")
    _fresh(session)
    memory = session.query(Memory).one()
    assert memory.decision.chosen == "SQS"
    assert memory.decision.alternatives == ["Kafka", "RabbitMQ"]


def test_create_over_an_existing_memory_overwrites_the_body(tool, session):
    memory = _add_memory(session)
    path = _path_of(memory)
    out = tool.create(path, "# Always pool database connections\n\nRewritten body text.\n")
    assert out == f"File created successfully at: {path}"
    _fresh(session)
    assert session.get(Memory, memory.id).content == "Rewritten body text."


# ── notes space ──


def test_notes_create_view_edit_delete(tool):
    created = tool.handle({
        "command": "create",
        "path": "/memories/notes/progress.md",
        "file_text": "step one done\nstep two pending\n",
    })
    assert created == "File created successfully at: /memories/notes/progress.md"

    viewed = tool.view("/memories/notes/progress.md")
    assert viewed == (
        "Here's the content of /memories/notes/progress.md with line numbers:\n"
        "     1\tstep one done\n"
        "     2\tstep two pending"
    )

    assert "/memories/notes/progress.md" in tool.view("/memories/notes")

    edited = tool.handle({
        "command": "str_replace",
        "path": "/memories/notes/progress.md",
        "old_str": "step two pending",
        "new_str": "step two done",
    })
    assert edited.startswith("The memory file has been edited.")
    assert "step two done" in tool.view("/memories/notes/progress.md")

    deleted = tool.handle({"command": "delete", "path": "/memories/notes/progress.md"})
    assert deleted == "Successfully deleted /memories/notes/progress.md"
    assert tool.view("/memories/notes/progress.md") == (
        "The path /memories/notes/progress.md does not exist. Please provide a valid path."
    )


def test_notes_insert_at_line(tool):
    tool.create("/memories/notes/todo.md", "alpha\nbravo\ncharlie\n")

    out = tool.handle({
        "command": "insert",
        "path": "/memories/notes/todo.md",
        "insert_line": 2,
        "insert_text": "bravo-and-a-half\n",
    })
    assert out == "The file /memories/notes/todo.md has been edited."
    view = tool.view("/memories/notes/todo.md")
    assert "     3\tbravo-and-a-half" in view

    at_top = tool.insert("/memories/notes/todo.md", 0, "zero\n")
    assert at_top.endswith("has been edited.")
    assert "     1\tzero" in tool.view("/memories/notes/todo.md")


def test_notes_insert_out_of_range(tool):
    tool.create("/memories/notes/todo.md", "alpha\n")
    out = tool.insert("/memories/notes/todo.md", 99, "nope\n")
    assert out == (
        "Error: Invalid `insert_line` parameter: 99. It should be within the "
        "range of lines of the file: [0, 1]"
    )


def test_notes_rename(tool):
    tool.create("/memories/notes/draft.md", "body\n")
    out = tool.handle({
        "command": "rename",
        "old_path": "/memories/notes/draft.md",
        "new_path": "/memories/notes/final.md",
    })
    assert out == "Successfully renamed /memories/notes/draft.md to /memories/notes/final.md"
    assert "body" in tool.view("/memories/notes/final.md")

    tool.create("/memories/notes/draft.md", "another\n")
    clash = tool.rename("/memories/notes/draft.md", "/memories/notes/final.md")
    assert clash == "Error: The destination /memories/notes/final.md already exists"


def test_rename_missing_source(tool):
    out = tool.rename("/memories/notes/ghost.md", "/memories/notes/other.md")
    assert out == "Error: The path /memories/notes/ghost.md does not exist"


def test_notes_and_knowledge_spaces_do_not_mix(tool):
    tool.create("/memories/notes/draft.md", "body\n")
    out = tool.rename("/memories/notes/draft.md", "/memories/canon/patterns/draft.md")
    assert out.startswith("Error: cannot move between the notes space")


def test_notes_secrets_are_redacted_on_write(tool):
    tool.create("/memories/notes/creds.md", "token sk-" + "a" * 30 + " here\n")
    assert "[REDACTED]" in tool.view("/memories/notes/creds.md")


# ── str_replace on memory-backed files ──


def test_str_replace_edits_the_memory_content(tool, session):
    memory = _add_memory(session)
    path = _path_of(memory)
    out = tool.handle({
        "command": "str_replace",
        "path": path,
        "old_str": "Reuse it everywhere.",
        "new_str": "Reuse it in every worker.",
    })
    assert out.startswith("The memory file has been edited.")
    assert f"Here's a snippet of {path} with line numbers:" in out

    _fresh(session)
    assert session.get(Memory, memory.id).content.endswith("Reuse it in every worker.")


def test_str_replace_requires_a_unique_match(tool, session):
    memory = _add_memory(session, content="repeat me\nrepeat me\n")
    out = tool.str_replace(_path_of(memory), "repeat me", "once")
    assert out == (
        "No replacement was performed. Multiple occurrences of old_str "
        "`repeat me` in lines: 1, 2. Please ensure it is unique"
    )
    assert is_error_result(out)
    _fresh(session)
    assert session.get(Memory, memory.id).content == "repeat me\nrepeat me\n"


def test_str_replace_missing_text(tool, session):
    memory = _add_memory(session)
    path = _path_of(memory)
    out = tool.str_replace(path, "not in there", "x")
    assert out == (
        f"No replacement was performed, old_str `not in there` did not appear "
        f"verbatim in {path}."
    )


def test_str_replace_on_the_generated_header_is_refused(tool, session):
    memory = _add_memory(session)
    out = tool.str_replace(_path_of(memory), f"id: {memory.id}", "id: hacked")
    assert "read-only" in out
    assert out.startswith("No replacement was performed")


def test_str_replace_on_missing_file(tool):
    out = tool.str_replace("/memories/canon/patterns/ghost.md", "a", "b")
    assert out == (
        "Error: The path /memories/canon/patterns/ghost.md does not exist. "
        "Please provide a valid path."
    )


# ── insert on memory-backed files ──


def test_insert_into_the_memory_body(tool, session):
    memory = _add_memory(session)
    path = _path_of(memory)
    lines, header_len = MemeeMemoryTool._memory_lines(memory)

    out = tool.handle({
        "command": "insert",
        "path": path,
        "insert_line": header_len,
        "insert_text": "Prefer a pool size of 2x CPU count.\n",
    })
    assert out == f"The file {path} has been edited."

    _fresh(session)
    assert session.get(Memory, memory.id).content.startswith(
        "Prefer a pool size of 2x CPU count."
    )


def test_insert_into_the_generated_header_is_refused(tool, session):
    memory = _add_memory(session)
    out = tool.insert(_path_of(memory), 1, "malicious: true\n")
    assert out.startswith("Error: lines 1-")
    assert "read-only" in out


def test_insert_on_missing_file(tool):
    out = tool.insert("/memories/canon/patterns/ghost.md", 0, "x\n")
    assert out == "Error: The path /memories/canon/patterns/ghost.md does not exist"


# ── delete / rename on memory-backed files ──


def test_delete_deprecates_rather_than_destroys(tool, session):
    memory = _add_memory(session)
    path = _path_of(memory)
    out = tool.handle({"command": "delete", "path": path})
    assert out == f"Successfully deleted {path}"

    _fresh(session)
    row = session.get(Memory, memory.id)
    assert row is not None, "delete must never hard-delete a memory row"
    assert row.deprecated_at is not None
    assert row.deprecated_reason == "deleted via the Anthropic memory tool"
    # And it disappears from the virtual tree.
    assert tool.view(path).endswith("does not exist. Please provide a valid path.")


def test_delete_of_the_root_is_refused(tool):
    assert tool.delete("/memories") == "Error: The /memories directory cannot be deleted"
    assert tool.delete("/memories/notes") == "Error: The /memories/notes directory cannot be deleted"


def test_delete_of_a_generated_directory_is_refused(tool, session):
    _add_memory(session)
    out = tool.delete("/memories/canon/patterns")
    assert "generated view of the Memee database" in out


def test_delete_missing_path(tool):
    assert tool.delete("/memories/canon/patterns/ghost.md") == (
        "Error: The path /memories/canon/patterns/ghost.md does not exist"
    )


def test_rename_retitles_the_memory(tool, session):
    memory = _add_memory(session)
    old = _path_of(memory)
    new = f"/memories/canon/patterns/reuse-one-connection-pool.{memory.id[:8]}.md"
    out = tool.handle({"command": "rename", "old_path": old, "new_path": new})

    assert out.startswith(f"Successfully renamed {old} to /memories/canon/patterns/")
    _fresh(session)
    assert session.get(Memory, memory.id).title == "Reuse one connection pool"


def test_rename_across_generated_directories_is_refused(tool, session):
    memory = _add_memory(session)
    out = tool.rename(_path_of(memory), "/memories/decisions/whatever.md")
    assert "cannot move between generated directories" in out


# ── dispatch ──


def test_unknown_command(tool):
    assert tool.handle({"command": "nope"}) == "Error: unknown command nope"


def test_callable_alias_matches_handle(tool):
    assert tool({"command": "view", "path": "/memories"}) == tool.handle(
        {"command": "view", "path": "/memories"}
    )


# ── writes are real writes: gate, canon, tags, audit ──


def _canon(session, **kw) -> Memory:
    return _add_memory(session, maturity=MaturityLevel.CANON.value, **kw)


@pytest.mark.parametrize(
    "command",
    [
        {"command": "create", "file_text": "# Rewritten title here\n\nand a new body."},
        {"command": "str_replace", "old_str": "Reuse it everywhere.", "new_str": "no"},
        {"command": "insert", "insert_line": 20, "insert_text": "smuggled line\n"},
    ],
)
def test_canon_is_read_only_through_the_memory_tool(tool, session, command):
    """A file handle must not be able to rewrite what the org validated."""
    memory = _canon(session)
    before = memory.content
    out = tool.handle({"path": _path_of(memory), **command})

    assert out.startswith("Error:")
    assert "protected from edits" in out
    assert is_error_result(out)
    _fresh(session)
    assert session.get(Memory, memory.id).content == before


def test_canon_cannot_be_retitled_either(tool, session):
    memory = _canon(session)
    out = tool.rename(
        _path_of(memory),
        f"/memories/canon/patterns/renamed-by-an-agent.{memory.id[:8]}.md",
    )
    assert "protected from edits" in out
    _fresh(session)
    assert session.get(Memory, memory.id).title == "Always pool database connections"


def test_an_edit_faces_the_same_validator_a_create_does(tool, session):
    """The overwrite branch used to skip the gate entirely."""
    memory = _add_memory(session)
    before = memory.content
    out = tool.create(_path_of(memory), "# x\n\nno")

    assert out.startswith("Error: the Memee quality gate rejected the edit")
    assert "Title must be at least 10 characters" in out
    assert "Content must be at least 15 characters" in out
    _fresh(session)
    row = session.get(Memory, memory.id)
    assert row.content == before
    assert row.title == "Always pool database connections"


def test_str_replace_cannot_gut_a_memory_past_the_gate(tool, session):
    memory = _add_memory(session, content="Open one pool per process and reuse it.")
    out = tool.str_replace(_path_of(memory), "Open one pool per process and reuse it.", "no")
    assert out.startswith("Error: the Memee quality gate rejected the edit")
    _fresh(session)
    assert session.get(Memory, memory.id).content.startswith("Open one pool")


def test_an_overwrite_returns_the_recomputed_canonical_path(tool, session):
    memory = _add_memory(session)
    out = tool.create(
        _path_of(memory),
        "# Reuse one connection pool per process\n\nOne pool, created at startup.",
    )
    _fresh(session)
    row = session.get(Memory, memory.id)
    assert row.title == "Reuse one connection pool per process"
    # The path is derived from the title, so the old one no longer resolves.
    assert out == f"File created successfully at: {_path_of(row)}"
    assert tool.view(_path_of(row)).startswith("Here's the content of")


def test_every_write_path_leaves_an_audit_row(tool, session):
    from memee.storage.models import AuditEvent

    created = tool.create("/memories/canon/patterns/http-timeouts.md", PATTERN_FILE)
    _fresh(session)
    memory = session.query(Memory).one()
    path = created.split("at: ")[-1]

    tool.str_replace(path, "always forgotten somewhere.", "forgotten on one client.")
    tool.insert(path, len(MemeeMemoryTool._memory_lines(memory)[0]), "Extra guidance.\n")
    tool.delete(path)

    _fresh(session)
    actions = [
        event.action
        for event in session.query(AuditEvent)
        .filter(AuditEvent.memory_id == memory.id)
        .all()
    ]
    assert actions.count("record") == 3, "create + str_replace + insert"
    assert actions.count("deprecate") == 1


def test_an_edit_resyncs_the_tag_index(tool, session):
    """FTS and MemoryTag drift silently when a write skips the sync."""
    from memee.storage.models import MemoryTag

    memory = _add_memory(session)
    session.query(MemoryTag).filter(MemoryTag.memory_id == memory.id).delete()
    session.commit()

    tool.str_replace(_path_of(memory), "Reuse it everywhere.", "Reuse it per worker.")

    _fresh(session)
    tags = {
        row.tag
        for row in session.query(MemoryTag).filter(MemoryTag.memory_id == memory.id)
    }
    assert tags == {"database", "performance"}


# ── notes on a symlinked home ──


def test_notes_work_when_home_is_a_symlink(db_engine, tmp_path):
    """A redirected or symlinked ``$HOME`` used to refuse every note write.

    The root was left unresolved while the target was resolved, so the
    containment check compared ``/tmp/...`` against ``/private/tmp/...``
    and read as traversal.
    """
    real_home = tmp_path / "real-home"
    (real_home / ".memee").mkdir(parents=True)
    linked_home = tmp_path / "linked-home"
    linked_home.symlink_to(real_home)

    tool = MemeeMemoryTool(
        db_url=str(tmp_path / "test.db"),
        notes_root=linked_home / ".memee" / "memory-tool-notes",
    )
    out = tool.create("/memories/notes/first.md", "a note written under a symlink\n")

    assert out == "File created successfully at: /memories/notes/first.md"
    written = real_home / ".memee" / "memory-tool-notes" / "first.md"
    assert written.read_text() == "a note written under a symlink\n"
    assert "first.md" in tool.view("/memories/notes")


def test_notes_traversal_is_still_refused(tool, notes_root, tmp_path):
    """The symlink fix must not become a way out of the notes tree."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.env").write_text("KEY=1\n")

    tool.create("/memories/notes/keep.md", "keeps the root on disk\n")
    (notes_root / "escape").symlink_to(outside)

    assert tool._notes_file("/memories/notes/../../secret.env") is None
    assert tool._notes_file("/memories/notes/escape/secret.env") is None
    assert "traversal" in tool.create("/memories/notes/escape/secret.env", "pwned")
    assert (outside / "secret.env").read_text() == "KEY=1\n"


def test_canon_only_view_hides_immature_memories(db_engine, tmp_path, session, notes_root):
    canon = _add_memory(session, maturity=MaturityLevel.CANON.value)
    _add_memory(
        session,
        title="Hypothesis about retry jitter",
        maturity=MaturityLevel.HYPOTHESIS.value,
    )
    strict = MemeeMemoryTool(
        db_url=str(tmp_path / "test.db"), notes_root=notes_root, canon_only=True
    )
    listing = strict.view("/memories/canon/patterns")
    assert _path_of(canon) in listing
    assert "hypothesis-about-retry-jitter" not in listing
