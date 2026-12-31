"""Anthropic Memory Tool adapter — Memee as the backing store.

The memory tool (``{"type": "memory_20250818", "name": "memory"}``) is
*client-side*: the API only asks for file operations, and the application
executes them against storage it controls. That makes the backend a free
choice — and this module makes the choice Memee.

An agent written straight against the Anthropic Messages API (no MCP, no
CLI) gets the whole institutional memory as a directory tree::

    /memories
    ├── canon/patterns/<slug>.<id8>.md     ← Memee memories, type=pattern
    ├── canon/lessons/<slug>.<id8>.md       ← type=lesson
    ├── canon/other/<slug>.<id8>.md         ← type=observation
    ├── decisions/<slug>.<id8>.md           ← type=decision (+ Decision row)
    ├── warnings/<severity>/<slug>.<id8>.md ← type=anti_pattern (+ AntiPattern)
    └── notes/…                             ← free-form agent scratch space

The layout is deliberately identical to the CMAM bridge
(``adapters/cmam.py``) — ``memory_to_cmam_path`` is imported, not
reimplemented — so an agent that learned the tree in a managed Claude
container finds the same shape here.

Reads are a rendered view of the DB. Writes go through the real Memee
machinery: the quality gate (validate → dedup → source classify → quality
score), tag-index sync, and provenance stamping with
``source_agent="memory-tool"``. A gate rejection comes back as a plain
``Error: …`` string in the ``tool_result`` rather than an exception, so the
model reads the reason and rewrites the file — the tool loop is the
teaching channel.

*Edits are writes too.* ``create`` over an existing file, ``str_replace``,
``insert`` and ``rename`` face the same validator a fresh create does, sync
the tag index afterwards, and leave an ``AuditEvent`` behind. A memory that
has reached ``validated`` or ``canon`` maturity is read-only through this
tool: its score was earned across projects and models, and a file handle is
not the place to rewrite it.

Two more deliberate design decisions:

*Deletes deprecate, they do not destroy.* ``delete`` on a memory-backed
path sets ``deprecated_at`` / ``deprecated_reason``; the row survives with
its evidence chain intact. Hard deletion is a separate concern (and, as of
this writing, a separate in-flight workstream) — an agent must not be able
to erase org history through a file handle.

*Notes live on the filesystem, not in the DB.* ``~/.memee/memory-tool-notes/``
(overridable via ``notes_root``) holds the free-form space. Adding a table
here would either drift from the Alembic chain — which
``tests/test_alembic_schema_parity.py`` exists to catch — or force an edit
to ``storage/models.py``. Notes are also genuinely file-shaped: unvalidated,
unscored scratch that must never enter the confidence pipeline. Anything
worth keeping gets written to a knowledge directory, where the gate sees it.

Usage::

    from memee.adapters.memory_tool import MemeeMemoryTool

    memory = MemeeMemoryTool()
    result = memory.handle({"command": "view", "path": "/memories"})

See ``docs/memory-tool-adapter.md`` for the Anthropic SDK ``tool_runner``
wiring.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy.orm import Session

from memee.adapters.cmam import _redact, memory_to_cmam_path
from memee.storage.models import (
    AntiPattern,
    Decision,
    MaturityLevel,
    Memory,
    MemoryType,
    Severity,
    utcnow,
)

logger = logging.getLogger("memee.memory_tool")


# ── Contract constants (docs: agents-and-tools/tool-use/memory-tool) ──

TOOL_DEFINITION: dict[str, str] = {"type": "memory_20250818", "name": "memory"}
"""The entire ``tools`` entry. Anthropic-provided tools carry no input schema."""

MEMORY_ROOT = "/memories"
NOTES_DIR = "/memories/notes"

#: Claude's own tool description says ``view`` truncates long files; the
#: model then pages through the rest with ``view_range``.
MAX_VIEW_CHARS = 16_000

#: Documented hard limit — files above it return an error instead of content.
MAX_VIEW_LINES = 999_999

_TRAVERSAL_RE = re.compile(r"(?:^|/)\.\.(?:/|$)|%2e%2e|%252e", re.IGNORECASE)
_ID8_SUFFIX_RE = re.compile(r"\.[0-9a-f]{8}$", re.IGNORECASE)

#: Writable knowledge directories → the ``MemoryType`` they mint.
_KNOWLEDGE_DIRS: dict[str, str] = {
    "/memories/canon/patterns": MemoryType.PATTERN.value,
    "/memories/canon/lessons": MemoryType.LESSON.value,
    "/memories/canon/other": MemoryType.OBSERVATION.value,
    "/memories/decisions": MemoryType.DECISION.value,
}
_SEVERITIES = {s.value for s in Severity}

#: Maturity levels the tool may read but never rewrite. A validated or canon
#: memory has been confirmed across projects and models; letting a file
#: handle overwrite one — keeping its confidence, its validation count and
#: its place in every brief — turns the strongest row in the store into the
#: cheapest thing to forge. Editing those goes through the explicit paths
#: (``memee record``/``validate``/``invalidate``, the MCP tools), which
#: leave an evidence trail behind them.
_PROTECTED_MATURITY = frozenset(
    {MaturityLevel.VALIDATED.value, MaturityLevel.CANON.value}
)

_WRITABLE_HINT = (
    "Write free-form notes under /memories/notes/, or knowledge under "
    "/memories/canon/patterns/, /memories/canon/lessons/, "
    "/memories/canon/other/, /memories/decisions/, or "
    "/memories/warnings/<critical|high|medium|low>/."
)


def is_error_result(text: str) -> bool:
    """True when ``text`` should be returned with ``is_error: true``.

    The docs let a handler return any string, but the reference messages
    have two shapes: hard errors start with ``Error:``, and the soft
    ``str_replace`` misses start with ``No replacement was performed``.
    Both belong in an error-flagged ``tool_result``.
    """
    return text.startswith("Error:") or text.startswith("No replacement was performed")


# ── Formatting helpers (exact strings from the tool docs) ──


def _human_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes}B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f}K"
    return f"{num_bytes / (1024 * 1024):.1f}M"


def _number_lines(lines: list[str], start: int = 1) -> str:
    """6-char right-aligned line number, tab, content. 1-indexed."""
    return "\n".join(f"{start + i:6d}\t{line}" for i, line in enumerate(lines))


def _listing(path: str, rows: list[tuple[int, str]]) -> str:
    header = (
        f"Here're the files and directories up to 2 levels deep in {path}, "
        "excluding hidden items and node_modules:"
    )
    body = "\n".join(f"{_human_size(size)}\t{entry}" for size, entry in rows)
    return f"{header}\n{body}" if body else header


def _not_found(path: str) -> str:
    return f"The path {path} does not exist. Please provide a valid path."


# ── Document parsing (file_text → title / tags / body) ──


def _parse_front_matter(text: str) -> tuple[dict[str, str], str]:
    """Split a leading ``---`` block off ``text``. Returns (fields, rest)."""
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return {}, text
    fields: dict[str, str] = {}
    for idx in range(1, len(lines)):
        line = lines[idx]
        if line.strip() == "---":
            return fields, "\n".join(lines[idx + 1 :])
        if ":" in line:
            key, _, value = line.partition(":")
            fields[key.strip().lower()] = value.strip()
    return {}, text  # unterminated block — treat as ordinary content


def _parse_list(value: str) -> list[str]:
    raw = (value or "").strip().strip("[]")
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_document(file_text: str) -> tuple[dict[str, str], str | None, str]:
    """``(front_matter, heading_title, body)`` for an agent-authored file."""
    fields, rest = _parse_front_matter(file_text or "")
    rest = rest.lstrip("\n")
    title: str | None = None
    if rest.startswith("# "):
        head, _, remainder = rest.partition("\n")
        title = head[2:].strip()
        rest = remainder.lstrip("\n")
    return fields, title, rest


def _title_from_filename(name: str) -> str:
    stem = name[:-3] if name.endswith(".md") else name
    stem = _ID8_SUFFIX_RE.sub("", stem)
    words = re.sub(r"[-_]+", " ", stem).strip()
    return words[:1].upper() + words[1:] if words else words


# ── The adapter ──


class MemeeMemoryTool:
    """Client-side handler for the six Anthropic memory-tool commands.

    ``handle(command)`` takes the ``input`` dict of a ``tool_use`` block and
    returns the string to put in the ``tool_result``. ``is_error_result()``
    tells the caller whether to set ``is_error``.

    Args:
        db_url: sqlite URL (``sqlite:///…``) or a plain path. ``None`` uses
            the configured Memee DB (``~/.memee/memee.db``).
        notes_root: where the free-form ``/memories/notes`` tree lives.
            Defaults to ``~/.memee/memory-tool-notes``.
        canon_only: when True the read view shows only what the CMAM bridge
            would push (canon + critical anti-patterns). Default False so a
            file the agent just wrote is visible in the next ``view`` — an
            agent that cannot see its own write loses trust in the store.
        redact: strip API-key-shaped strings on write (default True).
        agent: provenance label; ``MEMEE_AGENT`` still wins when set.
    """

    def __init__(
        self,
        db_url: str | Path | None = None,
        *,
        notes_root: str | Path | None = None,
        canon_only: bool = False,
        redact: bool = True,
        agent: str = "memory-tool",
    ) -> None:
        self.db_url = db_url
        self.canon_only = canon_only
        self.redact = redact
        self.agent = agent
        self._engine = None
        self._notes_root_override = Path(notes_root) if notes_root else None

    # ── plumbing ──

    @property
    def notes_root(self) -> Path:
        """Resolved late so a redirected ``$HOME`` (tests) is honoured."""
        if self._notes_root_override is not None:
            return self._notes_root_override
        return Path.home() / ".memee" / "memory-tool-notes"

    def _get_engine(self):
        if self._engine is None:
            from memee.storage.database import get_engine, init_db

            if self.db_url is None:
                self._engine = init_db(get_engine())
            else:
                raw = str(self.db_url)
                path = Path(raw[len("sqlite:///") :] if raw.startswith("sqlite:///") else raw)
                self._engine = init_db(get_engine(path))
        return self._engine

    def _session(self) -> Session:
        from memee.storage.database import get_session

        return get_session(self._get_engine())

    # ── path handling ──

    def _normalize(self, path: Any) -> tuple[str | None, str | None]:
        raw = str(path or "").strip()
        if not raw:
            return None, f"Error: Invalid path. Paths must start with {MEMORY_ROOT}"
        if _TRAVERSAL_RE.search(raw) or "\\" in raw or "\x00" in raw:
            return None, f"Error: Invalid path {raw}. Path traversal is not allowed"
        posix = PurePosixPath(raw)
        if not posix.is_absolute():
            return None, f"Error: Invalid path {raw}. Paths must start with {MEMORY_ROOT}"
        norm = str(posix)
        if norm != MEMORY_ROOT and not norm.startswith(MEMORY_ROOT + "/"):
            return None, f"Error: Invalid path {raw}. Paths must start with {MEMORY_ROOT}"
        return norm, None

    @staticmethod
    def _is_notes(path: str) -> bool:
        return path == NOTES_DIR or path.startswith(NOTES_DIR + "/")

    def _notes_file(self, path: str) -> Path | None:
        """Map a ``/memories/notes/...`` path onto disk, or None if it escapes.

        Both sides of the containment check are ``realpath``-normalised,
        unconditionally. The old code only resolved the root when it already
        existed, so on a machine whose ``$HOME`` is a symlink (a redirected
        test home, ``/tmp`` → ``/private/tmp`` on macOS, a home on a linked
        volume) the unresolved root never prefixed the resolved target and
        *every* first write was refused as traversal. ``os.path.realpath``
        is non-strict: it normalises a path whose leaf does not exist yet,
        which ``Path.resolve()`` on the target alone cannot be relied on to
        do consistently for a root that has never been created.
        """
        rel = path[len(NOTES_DIR) :].lstrip("/")
        root = Path(os.path.realpath(self.notes_root))
        target = (root / rel) if rel else root
        try:
            Path(os.path.realpath(target)).relative_to(root)
        except ValueError:
            return None
        return target

    def _knowledge_target(self, path: str) -> tuple[str, str, str] | None:
        """``(directory, memory_type, severity)`` for a writable knowledge path."""
        parent = str(PurePosixPath(path).parent)
        if parent in _KNOWLEDGE_DIRS:
            return parent, _KNOWLEDGE_DIRS[parent], ""
        if parent.startswith("/memories/warnings/"):
            severity = parent.rsplit("/", 1)[-1]
            if severity in _SEVERITIES:
                return parent, MemoryType.ANTI_PATTERN.value, severity
        return None

    # ── write guards ──

    @staticmethod
    def _protected(memory: Memory, path: str) -> str | None:
        """Refuse edits to a memory the org has already validated."""
        if (memory.maturity or "") in _PROTECTED_MATURITY:
            return (
                f"Error: {path} has reached {memory.maturity} maturity and is "
                f"protected from edits through the memory tool. Its confidence was "
                f"earned across projects and models; record a memory that "
                f"contradicts it, or invalidate it explicitly, instead of "
                f"rewriting it in place."
            )
        return None

    @staticmethod
    def _rejected(memory: Memory, title: str, content: str, path: str) -> str | None:
        """Run an edit past the quality gate's validator, as a create would be.

        Only the validation stage: dedup would match the memory against
        itself, and source/quality scoring belong to a *new* row. What
        matters is that an edit cannot leave behind something the gate
        would never have accepted in the first place — a two-character
        body under a one-word title.
        """
        from memee.engine.quality_gate import _validate_basic

        if memory.scope == "team":
            return (f"Error: {path} is a colleague's note from the team and is read-only "
                    f"here. Record a note of your own instead.")
        issues = _validate_basic(title, content, memory.tags or [], memory.type)
        if issues:
            return (
                f"Error: the Memee quality gate rejected the edit to {path}: "
                f"{'; '.join(issues)}"
            )
        return None

    def _commit_edit(
        self, session: Session, memory: Memory, before_hash: str | None
    ) -> None:
        """Persist an edit with its tag index and its audit row attached."""
        from memee.engine.tag_index import sync_memory_tags
        from memee.storage import audit

        sync_memory_tags(session, memory)
        audit.log_event(
            session,
            audit.ACTION_RECORD,
            memory,
            before_hash=before_hash,
            actor_agent=self.agent,
        )
        session.commit()

    # ── rendering ──

    def _visible_memories(self, session: Session) -> list[Memory]:
        if self.canon_only:
            from memee.adapters.cmam import iter_eligible_memories

            return iter_eligible_memories(session)
        # v2.4.21: the staging pen is not part of the filesystem an agent
        # sees. A staged memory that showed up as a file here would be
        # readable, editable and quotable — i.e. in circulation, which is
        # the one thing staging exists to prevent.
        from memee.storage.staging import active_memories

        return active_memories(
            session.query(Memory).filter(Memory.deprecated_at.is_(None))
        ).all()

    @staticmethod
    def _render_header(memory: Memory) -> list[str]:
        """Generated, read-only metadata block.

        Everything after these lines is ``memory.content`` verbatim — that
        exact mapping is what lets ``insert``/``str_replace`` address the
        line numbers the model saw in ``view`` and still write back to the
        right column. (``cmam.render_memory`` folds severity/trigger and the
        summary into the body, which would break the round-trip, so the
        layout is re-derived here and those fields ride in the header.)
        """
        lines = [
            "---",
            f"id: {memory.id}",
            f"type: {memory.type}",
            f"maturity: {memory.maturity}",
            f"confidence: {round(memory.confidence_score or 0.0, 3)}",
            f"validations: {memory.validation_count or 0}",
            f"projects: {memory.project_count or 0}",
            f"tags: [{', '.join(memory.tags or [])}]",
        ]
        ap = memory.anti_pattern if memory.type == MemoryType.ANTI_PATTERN.value else None
        if ap is not None:
            lines.append(f"severity: {ap.severity}")
            lines.append(f"trigger: {ap.trigger}")
            lines.append(f"consequence: {ap.consequence}")
            if ap.alternative:
                lines.append(f"alternative: {ap.alternative}")
        dec = memory.decision if memory.type == MemoryType.DECISION.value else None
        if dec is not None:
            lines.append(f"chosen: {dec.chosen}")
            if dec.alternatives:
                lines.append(f"over: {', '.join(map(str, dec.alternatives))}")
            if dec.outcome:
                lines.append(f"outcome: {dec.outcome}")
        lines += [
            "source: memee (header is generated; edits apply to the body below)",
            "---",
            "",
            f"# {memory.title}",
            "",
        ]
        return lines

    @classmethod
    def _memory_lines(cls, memory: Memory) -> tuple[list[str], int]:
        """``(all_lines, header_len)`` — body starts at index ``header_len``."""
        header = cls._render_header(memory)
        body = (memory.content or "").split("\n")
        return header + body, len(header)

    def _memory_text(self, memory: Memory) -> str:
        lines, _ = self._memory_lines(memory)
        return "\n".join(lines) + "\n"

    def _index(self, session: Session) -> dict[str, Memory]:
        """Virtual path → Memory, for every visible memory."""
        out: dict[str, Memory] = {}
        for memory in self._visible_memories(session):
            out[MEMORY_ROOT + memory_to_cmam_path(memory)] = memory
        return out

    def _note_paths(self) -> dict[str, Path]:
        root = self.notes_root
        if not root.exists():
            return {}
        out: dict[str, Path] = {}
        for item in sorted(root.rglob("*")):
            if item.is_dir() or item.name.startswith("."):
                continue
            rel = item.relative_to(root).as_posix()
            out[f"{NOTES_DIR}/{rel}"] = item
        return out

    def _files(self, session: Session) -> dict[str, int]:
        """Every virtual file path → size in bytes."""
        sizes: dict[str, int] = {}
        for path, memory in self._index(session).items():
            sizes[path] = len(self._memory_text(memory).encode("utf-8"))
        for path, real in self._note_paths().items():
            try:
                sizes[path] = real.stat().st_size
            except OSError:
                sizes[path] = 0
        return sizes

    # ── commands ──

    def view(self, path: str, view_range: list[int] | None = None) -> str:
        norm, err = self._normalize(path)
        if err:
            return err
        session = self._session()
        try:
            index = self._index(session)
            memory = index.get(norm)
            if memory is not None:
                lines, _ = self._memory_lines(memory)
                return self._render_file(norm, lines, view_range)

            if self._is_notes(norm):
                real = self._notes_file(norm)
                if real is not None and real.is_file():
                    text = real.read_text(encoding="utf-8", errors="replace")
                    body = text[:-1] if text.endswith("\n") else text
                    return self._render_file(norm, body.split("\n"), view_range)

            sizes = self._files(session)
            dirs = self._directories(sizes)
            if norm in dirs:
                return self._render_dir(norm, sizes, dirs)
            return _not_found(norm)
        finally:
            session.close()

    def _directories(self, sizes: dict[str, int]) -> dict[str, int]:
        """Directory path → aggregate byte size. Root and notes always exist."""
        dirs: dict[str, int] = {MEMORY_ROOT: 0, NOTES_DIR: 0}
        for path, size in sizes.items():
            parent = PurePosixPath(path).parent
            while True:
                key = str(parent)
                dirs[key] = dirs.get(key, 0) + size
                if key == MEMORY_ROOT:
                    break
                parent = parent.parent
        return dirs

    def _render_dir(
        self, path: str, sizes: dict[str, int], dirs: dict[str, int]
    ) -> str:
        base_depth = len(PurePosixPath(path).parts)
        rows: list[tuple[int, str]] = [(dirs.get(path, 0), path)]
        candidates = {**dirs, **sizes}
        for entry, size in candidates.items():
            if entry == path or not entry.startswith(path.rstrip("/") + "/"):
                continue
            if len(PurePosixPath(entry).parts) - base_depth > 2:
                continue
            rows.append((size, entry))
        rows[1:] = sorted(rows[1:], key=lambda row: row[1])
        return _listing(path, rows)

    def _render_file(
        self, path: str, lines: list[str], view_range: list[int] | None
    ) -> str:
        total = len(lines)
        if total > MAX_VIEW_LINES:
            return f"File {path} exceeds maximum line limit of {MAX_VIEW_LINES:,} lines."

        start = 1
        if view_range:
            try:
                start, end = int(view_range[0]), int(view_range[1])
            except (TypeError, ValueError, IndexError):
                return (
                    f"Error: Invalid `view_range` parameter: {view_range}. "
                    f"It should be a [start_line, end_line] pair."
                )
            if end == -1:
                end = total
            if start < 1 or start > total or end < start or end > total:
                return (
                    f"Error: Invalid `view_range` parameter: {view_range}. "
                    f"It should be within the range of lines of the file: [1, {total}]"
                )
            lines = lines[start - 1 : end]

        body = _number_lines(lines, start=start)
        clipped = ""
        if len(body) > MAX_VIEW_CHARS:
            body = body[:MAX_VIEW_CHARS]
            clipped = "\n<response clipped — use `view_range` to read the rest>"
        return f"Here's the content of {path} with line numbers:\n{body}{clipped}"

    def create(self, path: str, file_text: str = "") -> str:
        norm, err = self._normalize(path)
        if err:
            return err
        if norm == MEMORY_ROOT:
            return f"Error: {MEMORY_ROOT} is a directory"
        text = _redact(file_text or "") if self.redact else (file_text or "")

        if self._is_notes(norm):
            real = self._notes_file(norm)
            if real is None:
                return f"Error: Invalid path {path}. Path traversal is not allowed"
            if real.is_dir():
                return f"Error: {norm} is a directory"
            real.parent.mkdir(parents=True, exist_ok=True)
            real.write_text(text, encoding="utf-8")
            return f"File created successfully at: {norm}"

        session = self._session()
        try:
            existing = self._index(session).get(norm)
            if existing is not None:
                return self._overwrite_memory(session, existing, norm, text)
            return self._create_memory(session, norm, text)
        finally:
            session.close()

    def _overwrite_memory(
        self, session: Session, memory: Memory, path: str, text: str
    ) -> str:
        """``create`` over a path that already maps to a memory row.

        The same file operation as a fresh create, so it faces the same
        rules: protected maturity is refused, the validator runs, the tag
        index is resynced and the change is audited. Silently swapping the
        body of a scored, propagated memory — which is what this branch used
        to do — is the one write in the adapter that nothing else could see.
        """
        from memee.storage.audit import content_hash

        guard = self._protected(memory, path)
        if guard:
            return guard

        fields, heading, body = _parse_document(text)
        title = (fields.get("title") or heading or memory.title or "").strip()
        content = body.strip() or (memory.content or "")
        problem = self._rejected(memory, title, content, path)
        if problem:
            return problem

        before = content_hash(memory.content)
        memory.content = content
        memory.title = title[:500]
        self._commit_edit(session, memory, before)
        # The path is derived from the title, so a retitle moves the file.
        return f"File created successfully at: {MEMORY_ROOT + memory_to_cmam_path(memory)}"

    def _create_memory(self, session: Session, path: str, text: str) -> str:
        target = self._knowledge_target(path)
        if target is None:
            return f"Error: {path} is not a writable location. {_WRITABLE_HINT}"
        _, memory_type, severity = target

        fields, heading, body = _parse_document(text)
        title = (fields.get("title") or heading or _title_from_filename(
            PurePosixPath(path).name
        )).strip()
        content = body.strip()
        tags = _parse_list(fields.get("tags", "")) or [memory_type.replace("_", "-")]

        if memory_type == MemoryType.ANTI_PATTERN.value:
            missing = [f for f in ("trigger", "consequence") if not fields.get(f)]
            if missing:
                return (
                    f"Error: an anti-pattern needs {' and '.join(missing)} in the "
                    f"front matter. Write the file as:\n"
                    f"---\ntrigger: when this happens\n"
                    f"consequence: what goes wrong\ntags: [a, b]\n---\n"
                    f"# Title\n\nWhy and when."
                )

        # Identity-document / credential material never lands in the store —
        # every other write surface (CLI, MCP, profile, episodes, import) calls
        # is_hard_blocked, and this one had not. The Memory Tool tree is itself an
        # outbound delivery surface served to a Claude agent, so an SSN /
        # passport / national-id in the body must be refused, not just persisted
        # (classify_sensitivity only tags it; it does not stop the write).
        from memee.storage.realms import is_hard_blocked

        if is_hard_blocked(f"{title}\n{content}"):
            return (
                f"Error: {path} contains identity-document or credential "
                f"material and was refused."
            )

        from memee.engine.quality_gate import merge_duplicate, run_quality_gate

        gate = run_quality_gate(
            session, title, content, tags, memory_type, source="llm"
        )
        if not gate.accepted and gate.merged:
            existing = session.get(Memory, gate.merged_id)
            if existing is not None:
                merge_duplicate(
                    session, existing, content, tags,
                    new_title=title, similarity=gate.dedup_similarity,
                )
                merged_path = MEMORY_ROOT + memory_to_cmam_path(existing)
                return (
                    f"No file created: {path} duplicates an existing memory "
                    f"(similarity {gate.dedup_similarity:.2f}). The new detail was "
                    f"merged into {merged_path}."
                )
        if not gate.accepted:
            reasons = "; ".join(gate.issues) or gate.reason or "rejected"
            return f"Error: the Memee quality gate rejected {path}: {reasons}"

        memory = Memory(
            type=memory_type,
            title=title[:500],
            content=content,
            tags=tags,
            confidence_score=gate.initial_confidence,
            source_type=gate.source_type,
            quality_score=gate.quality_score,
        )
        from memee.provenance import stamp

        stamp(memory, default_agent=self.agent)
        # F4: an agent writing via the native Memory Tool must not slip personal
        # content onto a Pro brain whose policy forbids the personal realm.
        from memee import plugins

        plugins.classify_memory(memory)
        allowed, reason = plugins.check_write_allowed(memory, session)
        if not allowed:
            return f"Error: {reason or 'the personal realm is disabled by policy'}"
        session.add(memory)
        session.flush()

        if memory_type == MemoryType.ANTI_PATTERN.value:
            session.add(AntiPattern(
                memory_id=memory.id,
                severity=severity or Severity.MEDIUM.value,
                trigger=fields["trigger"],
                consequence=fields["consequence"],
                alternative=fields.get("alternative"),
            ))
        elif memory_type == MemoryType.DECISION.value:
            session.add(Decision(
                memory_id=memory.id,
                chosen=fields.get("chosen") or title,
                alternatives=_parse_list(fields.get("over", "")),
                criteria=_parse_list(fields.get("criteria", "")),
            ))

        self._commit_edit(session, memory, None)

        canonical = MEMORY_ROOT + memory_to_cmam_path(memory)
        return f"File created successfully at: {canonical}"

    def str_replace(self, path: str, old_str: str, new_str: str = "") -> str:
        norm, err = self._normalize(path)
        if err:
            return err
        if not old_str:
            return "Error: `old_str` is required for str_replace"
        replacement = _redact(new_str or "") if self.redact else (new_str or "")

        if self._is_notes(norm):
            real = self._notes_file(norm)
            if real is None or not real.is_file():
                return f"Error: The path {norm} does not exist. Please provide a valid path."
            text = real.read_text(encoding="utf-8", errors="replace")
            updated, problem = self._replace_once(text, old_str, replacement, norm)
            if problem:
                return problem
            real.write_text(updated, encoding="utf-8")
            return self._edited_snippet(norm, updated.split("\n"), old_str, replacement)

        session = self._session()
        try:
            memory = self._index(session).get(norm)
            if memory is None:
                return f"Error: The path {norm} does not exist. Please provide a valid path."
            guard = self._protected(memory, norm)
            if guard:
                return guard
            content = memory.content or ""
            updated, problem = self._replace_once(content, old_str, replacement, norm)
            if problem:
                header = "\n".join(self._render_header(memory))
                if old_str in header:
                    return (
                        f"No replacement was performed, old_str `{old_str}` is part of "
                        f"the generated metadata header of {norm}, which is read-only. "
                        f"Only the body below the header can be edited."
                    )
                return problem
            rejected = self._rejected(memory, memory.title or "", updated, norm)
            if rejected:
                return rejected
            from memee.storage.audit import content_hash

            before = content_hash(content)
            memory.content = updated
            self._commit_edit(session, memory, before)
            lines, _ = self._memory_lines(memory)
            return self._edited_snippet(norm, lines, old_str, replacement)
        finally:
            session.close()

    @staticmethod
    def _replace_once(
        text: str, old_str: str, new_str: str, path: str
    ) -> tuple[str, str | None]:
        count = text.count(old_str)
        if count == 0:
            return text, (
                f"No replacement was performed, old_str `{old_str}` did not appear "
                f"verbatim in {path}."
            )
        if count > 1:
            hits = [
                str(i + 1)
                for i, line in enumerate(text.split("\n"))
                if old_str in line
            ]
            return text, (
                f"No replacement was performed. Multiple occurrences of old_str "
                f"`{old_str}` in lines: {', '.join(hits)}. Please ensure it is unique"
            )
        return text.replace(old_str, new_str, 1), None

    @staticmethod
    def _edited_snippet(
        path: str, lines: list[str], old_str: str, new_str: str
    ) -> str:
        """Success string plus a few lines of context, per the docs."""
        needle = (new_str or old_str).split("\n")[0]
        hit = next((i for i, line in enumerate(lines) if needle in line), 0)
        start = max(0, hit - 2)
        window = lines[start : hit + 3]
        return (
            "The memory file has been edited.\n"
            f"Here's a snippet of {path} with line numbers:\n"
            f"{_number_lines(window, start=start + 1)}"
        )

    def insert(self, path: str, insert_line: int, insert_text: str = "") -> str:
        norm, err = self._normalize(path)
        if err:
            return err
        try:
            line_no = int(insert_line)
        except (TypeError, ValueError):
            return f"Error: Invalid `insert_line` parameter: {insert_line}."
        payload = _redact(insert_text or "") if self.redact else (insert_text or "")
        new_lines = payload.rstrip("\n").split("\n")

        if self._is_notes(norm):
            real = self._notes_file(norm)
            if real is None or not real.is_file():
                return f"Error: The path {norm} does not exist"
            text = real.read_text(encoding="utf-8", errors="replace")
            trailing = text.endswith("\n")
            lines = (text[:-1] if trailing else text).split("\n")
            if line_no < 0 or line_no > len(lines):
                return self._bad_insert_line(line_no, len(lines))
            lines[line_no:line_no] = new_lines
            real.write_text("\n".join(lines) + ("\n" if trailing else ""), encoding="utf-8")
            return f"The file {norm} has been edited."

        session = self._session()
        try:
            memory = self._index(session).get(norm)
            if memory is None:
                return f"Error: The path {norm} does not exist"
            guard = self._protected(memory, norm)
            if guard:
                return guard
            lines, header_len = self._memory_lines(memory)
            if line_no < 0 or line_no > len(lines):
                return self._bad_insert_line(line_no, len(lines))
            if line_no < header_len:
                return (
                    f"Error: lines 1-{header_len} of {norm} are the generated Memee "
                    f"metadata header and are read-only. Use insert_line >= "
                    f"{header_len} to write into the body."
                )
            body = lines[header_len:]
            offset = line_no - header_len
            body[offset:offset] = new_lines
            updated = "\n".join(body)
            rejected = self._rejected(memory, memory.title or "", updated, norm)
            if rejected:
                return rejected
            from memee.storage.audit import content_hash

            before = content_hash(memory.content)
            memory.content = updated
            self._commit_edit(session, memory, before)
            return f"The file {norm} has been edited."
        finally:
            session.close()

    @staticmethod
    def _bad_insert_line(line_no: int, n_lines: int) -> str:
        return (
            f"Error: Invalid `insert_line` parameter: {line_no}. It should be within "
            f"the range of lines of the file: [0, {n_lines}]"
        )

    def delete(self, path: str) -> str:
        """Remove a note, or *deprecate* a memory.

        Memory rows are never hard-deleted here: an agent holding a file
        handle must not be able to erase org history and its evidence
        chain. ``deprecated_at`` hides the row from every read path
        (search, briefing, this tree) while leaving it auditable and
        restorable. Physical deletion is a separate, operator-driven
        concern and is intentionally out of scope for this adapter.
        """
        norm, err = self._normalize(path)
        if err:
            return err
        if norm == MEMORY_ROOT:
            return f"Error: The {MEMORY_ROOT} directory cannot be deleted"

        if self._is_notes(norm):
            if norm == NOTES_DIR:
                return f"Error: The {NOTES_DIR} directory cannot be deleted"
            real = self._notes_file(norm)
            if real is None or not real.exists():
                return f"Error: The path {norm} does not exist"
            if real.is_dir():
                shutil.rmtree(real)
            else:
                real.unlink()
            return f"Successfully deleted {norm}"

        session = self._session()
        try:
            memory = self._index(session).get(norm)
            if memory is None:
                sizes = self._files(session)
                if norm in self._directories(sizes):
                    return (
                        f"Error: {norm} is a generated view of the Memee database and "
                        f"cannot be deleted. Delete the individual files inside it "
                        f"(each one deprecates its memory)."
                    )
                return f"Error: The path {norm} does not exist"
            from memee.storage import audit

            memory.deprecated_at = utcnow()
            memory.deprecated_reason = "deleted via the Anthropic memory tool"
            audit.log_event(
                session, audit.ACTION_DEPRECATE, memory, actor_agent=self.agent
            )
            session.commit()
            return f"Successfully deleted {norm}"
        finally:
            session.close()

    def rename(self, old_path: str, new_path: str) -> str:
        old_norm, err = self._normalize(old_path)
        if err:
            return err
        new_norm, err = self._normalize(new_path)
        if err:
            return err
        if old_norm in (MEMORY_ROOT, NOTES_DIR):
            return f"Error: The {old_norm} directory cannot be renamed"

        old_is_note, new_is_note = self._is_notes(old_norm), self._is_notes(new_norm)
        if old_is_note != new_is_note:
            return (
                "Error: cannot move between the notes space and the knowledge tree. "
                "Create the file in its destination instead so the quality gate sees it."
            )

        if old_is_note:
            src = self._notes_file(old_norm)
            dst = self._notes_file(new_norm)
            if src is None or not src.exists():
                return f"Error: The path {old_norm} does not exist"
            if dst is None:
                return f"Error: Invalid path {new_path}. Path traversal is not allowed"
            if dst.exists():
                return f"Error: The destination {new_norm} already exists"
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
            return f"Successfully renamed {old_norm} to {new_norm}"

        session = self._session()
        try:
            index = self._index(session)
            memory = index.get(old_norm)
            if memory is None:
                return f"Error: The path {old_norm} does not exist"
            guard = self._protected(memory, old_norm)
            if guard:
                # A rename *is* a retitle here, so it is an edit like the rest.
                return guard
            if str(PurePosixPath(old_norm).parent) != str(PurePosixPath(new_norm).parent):
                return (
                    f"Error: a memory cannot move between generated directories — the "
                    f"directory is derived from its type. Rename within "
                    f"{PurePosixPath(old_norm).parent} to retitle it."
                )
            title = _title_from_filename(PurePosixPath(new_norm).name)
            if not title:
                return f"Error: Invalid destination {new_norm}"
            if memory.scope == "team":
                return f"Error: {old_norm} is a colleague's note from the team and is read-only here."
            memory.title = title[:500]
            session.flush()
            canonical = MEMORY_ROOT + memory_to_cmam_path(memory)
            if canonical != old_norm and canonical in index:
                session.rollback()
                return f"Error: The destination {canonical} already exists"
            self._commit_edit(session, memory, None)
            return f"Successfully renamed {old_norm} to {canonical}"
        finally:
            session.close()

    # ── dispatch ──

    def handle(self, command: dict[str, Any]) -> str:
        """Execute one memory ``tool_use`` input and return the result string."""
        payload = command or {}
        name = payload.get("command")
        try:
            if name == "view":
                return self.view(payload.get("path"), payload.get("view_range"))
            if name == "create":
                return self.create(payload.get("path"), payload.get("file_text", ""))
            if name == "str_replace":
                return self.str_replace(
                    payload.get("path"),
                    payload.get("old_str", ""),
                    payload.get("new_str", "") or "",
                )
            if name == "insert":
                return self.insert(
                    payload.get("path"),
                    payload.get("insert_line", 0),
                    payload.get("insert_text", ""),
                )
            if name == "delete":
                return self.delete(payload.get("path"))
            if name == "rename":
                return self.rename(payload.get("old_path"), payload.get("new_path"))
        except Exception as exc:  # never break the agent's tool loop
            logger.exception("memory tool command failed: %s", name)
            return f"Error: {type(exc).__name__}: {exc}"
        return f"Error: unknown command {name}"

    # Convenience for the SDK helper surfaces, which pass the raw input dict.
    __call__ = handle
