"""Session write-back — mine a finished conversation for what it taught.

Until now the loop only closed halfway. The Stop hook fires
``memee learn --auto``, which reviews the working-tree diff against
memories that *already exist*: it validates, it invalidates, it records
impact — but it has never created a single memory. Everything an agent
learned by being corrected out loud ("no, never call that without a
timeout") died with the session that learned it.

This module reads the other half: the transcript. Claude Code writes one
JSONL file per session, and that file is a record of every correction the
operator made and every summary the agent wrote. Three heuristics mine it,
without an LLM in the loop:

``correction``
    A user turn carrying a corrective marker ("no,", "wrong", "never",
    "don't", "pozor na", "špatně") plus the assistant turn that answered
    it. Prohibitions become anti-patterns; the rest become lessons.

``marker``
    An explicit ``memee:`` / ``zapamatuj si`` / ``remember this`` in a
    user turn. The operator said "store this", so it is stored verbatim.

``handoff``
    The final assistant turn, when it reads like unfinished work — "next
    steps", "still need", "zbývá", "TODO". That is not knowledge and the
    quality gate is right to refuse it, so it goes to the context store
    instead, where the next session picks it up by handle.

Every mined *memory* goes through the quality gate with ``source="llm"``
(0.8× confidence), which means most candidates are rejected. That is the
design, not a failure: the gate is the reason a transcript miner can be
this blunt without turning the knowledge base into a chat log.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import time
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

logger = logging.getLogger(__name__)

from sqlalchemy.orm import Session

# ── Heuristic vocabulary ────────────────────────────────────────────────
#
# Deliberately bilingual (cs/en): Memee's own operator corrects in Czech
# half the time, and a marker list that only speaks English would mine
# half a transcript. Ordering matters only for reporting.

_PROHIBITION = re.compile(
    r"(?:\bdon'?t\b|\bdo not\b|\bnever\b|\bavoid\b|\bstop using\b"
    r"|\bnedělej\b|\bnepoužívej\b|\bnikdy\b|\bpozor na\b)",
    re.IGNORECASE,
)

# ``must`` is deliberately absent: in English it is an instruction word
# ("the tool must write JSON"), not a correction word, and it was the one
# marker that produced a false positive from a *leading* position on the
# 189-transcript corpus. ``musíš`` stays — second person, addressed at the
# agent, which is what a correction sounds like.
_CORRECTION = re.compile(
    r"(?:^|\W)(?:no,|ne,|nope\b|wrong\b|incorrect\b|that'?s not\b"
    r"|actually,|always\b|špatn|chyba\b|nefunguje\b|musíš\b"
    r"|má být\b|to není\b)",
    re.IGNORECASE,
)

_MARKER = re.compile(
    r"(?:memee\s*:|remember this|remember that|remember\s*:|save this|save that|"
    r"keep this|note this|make a note|"
    # Czech
    r"zapamatuj si|zapamatovat|ulož si( to| tohle| tuto)?|ulož to|poznamenej si)",
    re.IGNORECASE,
)

_NEXT_STEPS = re.compile(
    r"(?:next steps?\b|remaining\b|still (?:need|needs|to do|missing)\b"
    r"|left to do\b|follow[- ]up\b|not finished\b|unfinished\b|todo\b"
    r"|zbývá\b|zbyva\b|pokračovat\b|příště\b|rozděláno\b)",
    re.IGNORECASE,
)

# Content the harness injects into the transcript that is not conversation.
#
# Claude Code files several kinds of machine output under the *user* role:
# system reminders, subagent completion reports (``<task-notification>``),
# slash-command echoes, local command stdout. Mining those produced the
# funniest possible failure in testing — Memee learning lessons from its
# own subagents' status blocks — so anything wearing an XML wrapper is
# stripped, and a turn that is *only* wrapper is dropped entirely.
_WRAPPED_BLOCKS = re.compile(
    r"<(system-reminder|task-notification|local-command-caveat"
    r"|local-command-stdout|local-command-stderr|command-message"
    r"|command-args|command-name|user-prompt-submit-hook)>"
    r".*?</\1>",
    re.DOTALL | re.IGNORECASE,
)
# A human does not open a message with a raw XML tag; the harness always
# does. Cheaper and more durable than enumerating every wrapper name.
_OPENS_WITH_TAG = re.compile(r"^<[a-zA-Z][\w.-]*(?:\s[^>]*)?/?>")
_HARNESS_PREFIXES = (
    "[Request interrupted",
    "Caveat: The messages below",
    # Auto-compaction writes its summary in as a user turn. It quotes the
    # whole conversation, corrections included, so mining it re-learns
    # everything at one remove and with the wrong title.
    "This session is being continued from a previous conversation",
    "Analysis:",
)

# Excerpt caps. A transcript turn can be thousands of lines of pasted log;
# a memory body that long is unreadable and blows the briefing budget.
MAX_TITLE = 110
# A correction is short and reactive: "no, never call that without a
# timeout". A 4 KB task specification that happens to contain the word
# "never" once is a brief, not a correction — and mining it produced the
# single largest false-positive class when this ran over 189 real
# transcripts (long pasted specs, titled by their first heading line).
# The length cap is the cheapest honest separator between the two.
MAX_CORRECTION_CHARS = 1200
# …and it leads with it. Over the same corpus all 13 genuine corrections
# put their marker inside the first 100 characters, while every false
# positive buried it further down — a task brief with "Do not …" in a
# constraints section 700 chars in, a pasted SSH key list containing
# "Never". Position is the second cheap separator, and an empirical one.
MAX_MARKER_OFFSET = 100
MAX_USER_EXCERPT = 600
MAX_ASSISTANT_EXCERPT = 900
# Below this many chars after "remember this", the user is pointing at the
# agent's PRIOR turn (the analysis just produced), not supplying new content —
# so we save that assistant turn instead of the bare reference.
_MARKER_MIN_BODY = 40
MAX_CONTEXT_BODY = 6000
MAX_CANDIDATES = 40

# A SessionEnd hook must return in seconds, and a long-running session can
# leave a transcript hundreds of MB large (pasted logs, big tool outputs).
# Above this cap we read only the tail — the corrections and handoff worth
# mining are near the end of a conversation, not buried in its first
# megabyte — and log that we truncated. Env-tunable for the rare operator
# who wants the whole file. ~20 MB default.
MAX_TRANSCRIPT_BYTES = 20 * 1024 * 1024
#: The name Codex gives itself over MCP; its transcripts are credited to it.
CODEX_AGENT = "codex-mcp-client"
#: Citing a memory this soon after it was written is a receipt, not a use.
CITATION_ECHO_SECONDS = 30 * 60


# ── Tag inference (shared with feedback.py's diff minting) ──────────────

_TAG_KEYWORDS: dict[str, tuple[str, ...]] = {
    "python": ("python", ".py", "pytest", "pip install", "django", "flask", "fastapi", "sqlalchemy"),
    "javascript": ("javascript", ".js", "npm ", "node ", "yarn "),
    "typescript": ("typescript", ".ts", ".tsx"),
    "react": ("react", "usestate", "useeffect", ".jsx"),
    "sql": ("sql", "sqlite", "postgres", "select ", "database", "migration"),
    "git": ("git ", "commit", "rebase", "merge conflict", "branch"),
    "testing": ("pytest", "unittest", "test_", "assert "),
    "docker": ("docker", "docker-compose", "dockerfile"),
    "shell": ("bash", "zsh", ".sh", "shell script"),
    "api": ("endpoint", "http", "rest api", " api ", "openapi"),
    "security": ("secret", "api key", "password", "token", "auth"),
    "docs": (".md", "readme", "changelog", "documentation"),
    "config": (".json", ".yaml", ".yml", ".toml", "settings.json"),
}

_EXT_TAGS: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "react", ".jsx": "react",
    ".go": "go", ".rs": "rust", ".rb": "ruby", ".java": "java",
    ".sql": "sql", ".sh": "shell", ".bash": "shell", ".zsh": "shell",
    ".md": "docs", ".rst": "docs",
    ".json": "config", ".yaml": "config", ".yml": "config", ".toml": "config",
    ".css": "css", ".scss": "css", ".html": "html",
}

_MAX_TAGS = 5


def tags_from_paths(paths) -> list[str]:
    """Tags implied by a set of touched file paths (extension → stack)."""
    out: list[str] = []
    for raw in paths or []:
        tag = _EXT_TAGS.get(Path(str(raw)).suffix.lower())
        if tag and tag not in out:
            out.append(tag)
    return out


def tags_from_text(text: str) -> list[str]:
    """Tags implied by prose: stack keywords and file extensions in it."""
    low = (text or "").lower()
    out: list[str] = []
    for tag, needles in _TAG_KEYWORDS.items():
        if any(n in low for n in needles) and tag not in out:
            out.append(tag)
    return out


def infer_tags(text: str, *, paths=None, project: str = "") -> list[str]:
    """At least one tag, because the quality gate requires one.

    Stack tags come first (they are what the router matches on). When
    nothing at all is recognisable the project's own name is used — a
    memory scoped to one project is still findable — and failing that a
    literal ``session-learning`` marks where it came from.
    """
    tags = tags_from_paths(paths)
    for tag in tags_from_text(text):
        if tag not in tags:
            tags.append(tag)
    if not tags:
        name = Path(project).name.strip().lower() if project else ""
        name = re.sub(r"[^a-z0-9_-]+", "-", name).strip("-")
        tags = [name] if name else ["session-learning"]
    return tags[:_MAX_TAGS]


# ── Transcript parsing ──────────────────────────────────────────────────


@dataclass
class Turn:
    """One conversational turn, flattened to prose."""

    role: str
    text: str
    index: int = 0
    # The harness's own ISO-8601 stamp for the turn, when it wrote one.
    # Used only to date the session episode; empty is normal and harmless.
    timestamp: str = ""


def _flatten_content(content) -> str:
    """Prose from a message ``content``: string, or a list of blocks.

    Tool calls and tool results carry no lesson worth mining and are the
    bulk of a Claude Code transcript by volume, so only ``text`` blocks
    survive. A turn made entirely of tool traffic flattens to ``""`` and
    is dropped by the caller.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "\n".join(p for p in parts if p)


def _clean(text: str) -> str:
    text = _WRAPPED_BLOCKS.sub(" ", text or "").strip()
    if not text or text.startswith(_HARNESS_PREFIXES):
        return ""
    if _OPENS_WITH_TAG.match(text):
        return ""
    return re.sub(r"[ \t]+", " ", text).strip()


def _read_transcript_text(path) -> str:
    """Tail-aware raw text of a transcript, or ``""`` when it can't be read.

    Factored out of :func:`parse_transcript` so :func:`parse_tool_events` —
    the tool_use/tool_result pass added for behaviour-based usage credit —
    reads exactly the same window of the file. Both passes then enumerate
    ``raw_text.splitlines()`` the same way, so a :class:`Turn`'s ``index``
    and a :class:`ToolEvent`'s ``index`` are comparable line positions in
    one shared coordinate system, not two independently-truncated ones.
    """
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return ""
    # A FIFO or character device named as ``transcript_path`` would block the
    # read forever, and a SessionEnd hook that never returns is a hung shell at
    # the end of every session. Only a regular file is a transcript.
    if not stat.S_ISREG(st.st_mode):
        logger.warning("transcript %s is not a regular file; refusing to read it", p)
        return ""
    size = st.st_size

    cap = _max_transcript_bytes()
    try:
        if size > cap and codex_meta(p):
            return _codex_messages_text(p, cap)
        if size > cap:
            # Tail-read the last ``cap`` bytes rather than the whole file, then
            # drop the first (probably partial) line. The mineable signal — the
            # last correction, the handoff — lives at the end of a session.
            with p.open("rb") as fh:
                fh.seek(size - cap)
                blob = fh.read()
            raw_text = blob.decode("utf-8", errors="replace")
            nl = raw_text.find("\n")
            if nl != -1:
                raw_text = raw_text[nl + 1:]
            logger.info(
                "transcript %s is %d bytes (> %d cap); mined the last %d bytes only",
                p, size, cap, cap,
            )
        else:
            raw_text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return raw_text


def _codex_messages_text(path: Path, cap: int) -> str:
    """The message lines of a long Codex rollout, newest ``cap`` characters.

    Tool output and screenshots are ~95 % of such a file, so a byte tail kept
    a few of the last answers and lost the conversation. Only the type markers
    at the start of a line are looked at; the rest is never parsed.
    """
    kept: list[str] = []
    with path.open("rb") as fh:
        for raw in fh:
            head = raw[:400]
            if b'"response_item"' in head and b'"message"' in head and len(raw) < 1 << 20:
                kept.append(raw.decode("utf-8", errors="replace"))
    total = 0
    for i in range(len(kept) - 1, -1, -1):
        total += len(kept[i])
        if total > cap:
            return "".join(kept[i + 1:])
    return "".join(kept)


def _from_codex(entry: dict, *, commentary: bool = False) -> dict:
    """A Codex rollout line as a Claude-Code-shaped entry.

    Codex wraps everything in ``{"type", "payload"}``. Only user messages and
    the assistant's final answers are conversation; ``commentary`` is progress
    chatter (kept only with ``commentary=True``: Codex cites most memories
    there) and the injected ``AGENTS.md`` block is not the user speaking.
    Any other entry is returned unchanged.
    """
    payload = entry.get("payload")
    if not isinstance(payload, dict):
        return entry
    if entry.get("type") != "response_item" or payload.get("type") != "message":
        return {"type": "system"}
    role = payload.get("role")
    if role == "assistant" and payload.get("phase") == "commentary" and not commentary:
        return {"type": "system"}
    texts = [
        str(b.get("text") or "") for b in payload.get("content") or []
        if isinstance(b, dict) and b.get("type") in ("input_text", "output_text")
    ]
    if role == "user":
        texts = [t for t in texts if not t.lstrip().startswith(
            ("# AGENTS.md instructions", "<environment_context", "<image", "</image"))]
    return {
        "type": role, "timestamp": entry.get("timestamp"),
        "message": {"role": role, "content": "\n".join(texts)},
    }


def codex_meta(path) -> dict:
    """The ``session_meta`` payload a Codex rollout opens with, or ``{}``."""
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as fh:
            entry = json.loads(fh.readline())
    except (OSError, ValueError):
        return {}
    if not isinstance(entry, dict) or entry.get("type") != "session_meta":
        return {}
    payload = entry.get("payload")
    return payload if isinstance(payload, dict) else {}


# Lines of a Claude Code transcript that are not turns. A request blob repeats
# messages in the wording sent to the model, harness text included.
_NOT_TURNS = ("summary", "system", "progress", "api-request-blob")


def _typed_while_working(entry: dict) -> dict:
    """A message the person sent while the agent was working, as a user turn.

    Claude Code files it as an attachment, next to queued machine output
    (subagent reports), which stays out."""
    queued = entry.get("attachment")
    if not isinstance(queued, dict) or queued.get("type") != "queued_command":
        return entry
    origin = queued.get("origin")
    human = queued.get("humanTurn") or (
        isinstance(origin, dict) and origin.get("kind") == "human")
    if queued.get("commandMode") != "prompt" or not human or entry.get("isSidechain"):
        return entry
    return {"type": "user", "content": queued.get("prompt"),
            "timestamp": entry.get("timestamp")}


def parse_transcript(path, *, commentary: bool = False) -> list[Turn]:
    """Read a Claude Code JSONL transcript into user/assistant turns.

    Unreadable lines are skipped rather than raised on: a transcript is
    written live by another process and the last line may be a partial
    write at the moment a SessionEnd hook reads it.
    """
    turns: list[Turn] = []
    raw_text = _read_transcript_text(path)
    if not raw_text:
        return turns

    for idx, line in enumerate(raw_text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(entry, dict) or entry.get("isMeta"):
            continue
        entry = _typed_while_working(_from_codex(entry, commentary=commentary))
        if entry.get("type") in _NOT_TURNS:
            continue

        message = entry.get("message")
        if isinstance(message, dict):
            role = str(message.get("role") or entry.get("type") or "")
            content = message.get("content")
        else:
            role = str(entry.get("role") or entry.get("type") or "")
            content = entry.get("content", entry.get("text", ""))

        if role not in ("user", "assistant"):
            continue
        text = _clean(_flatten_content(content))
        if not text:
            continue
        turns.append(Turn(
            role=role,
            text=text,
            index=idx,
            timestamp=str(entry.get("timestamp") or ""),
        ))
    return turns


def _max_transcript_bytes() -> int:
    """Byte cap for a transcript before tail-reading. Env-tunable."""
    raw = os.environ.get("MEMEE_MAX_TRANSCRIPT_BYTES")
    if raw is None:
        return MAX_TRANSCRIPT_BYTES
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return MAX_TRANSCRIPT_BYTES
    return val if val > 0 else MAX_TRANSCRIPT_BYTES


def transcript_session_id(path) -> str:
    """The ``sessionId`` the transcript declares, when it declares one."""
    codex = codex_meta(path)
    if codex.get("id"):
        return str(codex["id"])[:255]
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as fh:
            for _ in range(20):
                line = fh.readline()
                if not line:
                    break
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(entry, dict):
                    sid = entry.get("sessionId") or entry.get("session_id")
                    if sid:
                        return str(sid)[:255]
    except OSError:
        return ""
    return ""


# ── Tool-grounded usage evidence (behaviour-based, second evidence source) ─
#
# ``engine/outcome.py``'s implicit credit reads one signal: the briefing
# SHOWED a memory and the task then went well. That is real evidence, but it
# is passive — the memory could have sat in the routed layer unread. This is
# a second, more direct signal read straight out of the transcript: the agent
# actively pulled a memory up (``memory_get`` or ``get_briefing``) and then
# visibly used it — cited its hash, or quoted its title — later in the same
# conversation. "Actively looked it up and then referred back to it" is
# stronger evidence of genuine use than "it was on the list", so it is worth
# mining even where outcome.py's own signal never fires (no diff, no commit,
# no briefing corroboration at all — a pure Q&A session can still demonstrate
# real usage this way).
#
# Credited through the identical usage-only path implicit credit uses
# (``outcome.credit_usage`` — application_count / last_applied_at /
# hypothesis→tested, never confidence) and the identical audit-based
# once-per-memory-per-session dedupe (any ``USAGE_CREDIT_ACTIONS`` row,
# checked the same way ``engine/outcome._audit_credited_ids`` checks them;
# logged under its own verb, ``usage_grounded``),
# so a memory already credited by the Stop hook this session is skipped here
# and vice versa — the two paths compose without double-counting.

# MCP tool names travel through the transcript with a server prefix that
# varies by install (``mcp__memee__memory_get``, ``mcp__claude_ai_Memee__
# memory_get`` for a remote connector, …). Matching on the suffix is what
# survives that variance.
_TOOL_NAME_MEMORY_GET = re.compile(r"(?:^|_)memory_get$", re.IGNORECASE)
_TOOL_NAME_GET_BRIEFING = re.compile(r"(?:^|_)get_briefing$", re.IGNORECASE)

# A title shorter than this is too generic to trust as a "the assistant
# quoted it" match — short titles collide ("Use timeouts" could be quoted by
# coincidence in unrelated prose). Citations (``[mem:xxxx]``) have no such
# floor: an 8-hex-char token essentially never collides.
_TITLE_QUOTE_MIN_CHARS = 20

# Bounds a pathological transcript (hundreds of memory_get calls) from
# turning one SessionEnd hook into an unbounded scan.
MAX_TOOL_EVENTS = 200


@dataclass
class ToolEvent:
    """One ``memory_get`` / ``get_briefing`` tool_use → tool_result pair.

    ``index`` is the tool_result's line position in the same
    ``raw_text.splitlines()`` coordinate space a :class:`Turn`'s ``index``
    lives in (both come from :func:`_read_transcript_text`), so "did this
    assistant turn come after the tool call that surfaced the memory" is a
    plain integer comparison.
    """

    kind: str  # "memory_get" | "get_briefing"
    index: int
    result_text: str


def parse_tool_events(path) -> list[ToolEvent]:
    """``memory_get`` / ``get_briefing`` tool_use → tool_result pairs, in
    transcript order. Never raises: an unreadable or malformed transcript
    yields an empty list, same contract as :func:`parse_transcript`.
    """
    raw_text = _read_transcript_text(path)
    if not raw_text:
        return []

    pending: dict[str, str] = {}  # tool_use_id -> kind
    events: list[ToolEvent] = []

    for idx, line in enumerate(raw_text.splitlines()):
        if len(events) >= MAX_TOOL_EVENTS:
            break
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(entry, dict) or entry.get("isMeta"):
            continue
        if entry.get("type") in _NOT_TURNS:
            continue

        message = entry.get("message")
        if isinstance(message, dict):
            content = message.get("content")
        else:
            content = entry.get("content")
        if not isinstance(content, list):
            continue

        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use":
                name = str(block.get("name") or "")
                use_id = str(block.get("id") or "")
                if not use_id:
                    continue
                if _TOOL_NAME_MEMORY_GET.search(name):
                    pending[use_id] = "memory_get"
                elif _TOOL_NAME_GET_BRIEFING.search(name):
                    pending[use_id] = "get_briefing"
            elif btype == "tool_result":
                use_id = str(block.get("tool_use_id") or "")
                kind = pending.pop(use_id, "")
                if not kind:
                    continue
                text = _flatten_content(block.get("content"))
                if not text:
                    continue
                events.append(ToolEvent(kind=kind, index=idx, result_text=text))
    return events


def _memories_shown_via_tools(
    session: Session, events: list[ToolEvent]
) -> dict[str, tuple[str, str, int]]:
    """``{memory_id: (short_hash, title, first_seen_index)}`` for every
    memory a ``memory_get``/``get_briefing`` tool call actually surfaced.
    """
    from memee.engine.citations import short_hash
    from memee.engine.telemetry import _resolve_short_hashes, routed_hashes
    from memee.storage.models import Memory

    shown: dict[str, tuple[str, str, int]] = {}
    briefing_ids_pending: dict[str, int] = {}  # memory_id -> first_seen_index

    for ev in events:
        if ev.kind == "memory_get":
            try:
                payload = json.loads(ev.result_text)
            except (ValueError, TypeError):
                continue
            mem = payload.get("memory") if isinstance(payload, dict) else None
            mem_id = str(mem.get("id") or "") if isinstance(mem, dict) else ""
            if not mem_id or mem_id in shown:
                continue
            shown[mem_id] = (short_hash(mem_id), str(mem.get("title") or ""), ev.index)
        elif ev.kind == "get_briefing":
            hashes = routed_hashes(ev.result_text)
            if not hashes:
                continue
            try:
                ids = _resolve_short_hashes(session, hashes)
            except Exception:  # pragma: no cover — a lookup failure loses signal, not the hook
                ids = []
            for mem_id in ids:
                if mem_id not in shown and mem_id not in briefing_ids_pending:
                    briefing_ids_pending[mem_id] = ev.index

    if briefing_ids_pending:
        try:
            rows = (
                session.query(Memory.id, Memory.title)
                .filter(Memory.id.in_(list(briefing_ids_pending)))
                .all()
            )
        except Exception:  # pragma: no cover — a title lookup failure loses signal only
            rows = []
        for mem_id, title in rows:
            shown[mem_id] = (
                short_hash(mem_id), str(title or ""), briefing_ids_pending[mem_id],
            )

    return shown


def _find_tool_grounded_matches(
    turns: list[Turn], shown: dict[str, tuple[str, str, int]]
) -> set[str]:
    """Ids from ``shown`` that a LATER assistant turn actually referenced —
    by ``[mem:<hash>]`` citation, or by quoting a substantial run of the
    title. Conservative: a title shorter than ``_TITLE_QUOTE_MIN_CHARS`` is
    never trusted as a quote match on its own (see module docstring).
    """
    if not shown:
        return set()
    matched: set[str] = set()
    for turn in turns:
        if turn.role != "assistant" or not turn.text:
            continue
        cited = {m.lower() for m in _CITE_RE.findall(turn.text)}
        text_low = turn.text.lower()
        for mem_id, (h, title, first_idx) in shown.items():
            if mem_id in matched or turn.index <= first_idx:
                continue
            if h.lower() in cited:
                matched.add(mem_id)
                continue
            norm_title = re.sub(r"\s+", " ", (title or "").strip().lower())
            if len(norm_title) >= _TITLE_QUOTE_MIN_CHARS and norm_title in text_low:
                matched.add(mem_id)
    return matched


def credit_tool_grounded_usage(
    session: Session,
    path,
    turns: list[Turn],
    *,
    session_id: str = "",
    exclude_memory_ids=(),
    project: str = "",
    agent: str = "",
) -> dict:
    """Credit memories the transcript shows were actually looked up AND used.

    See the module comment above :data:`_TOOL_NAME_MEMORY_GET` for the
    reasoning. Returns ``{"credited": int, "memories": [id, …], "titles":
    [str, …]}``. Never raises — this runs from the SessionEnd hook path.

    When the Stop hook already recorded this session as *corroborated* (a
    non-fix commit landed / tests passed — ``behavioral.session_corroborated``),
    the same used-and-referenced memories also earn fractional behavioural
    evidence (``engine/behavioral.py``). Without that corroboration, usage
    credit is all they get.
    """
    receipt: dict = {"credited": 0, "memories": [], "titles": []}
    try:
        from memee.engine.outcome import (
            _outcome_learning_enabled,
            credit_usage,
            max_per_session,
        )
        from memee.engine.telemetry import _usage_learning_enabled
        from memee.storage.audit import (
            ACTION_USAGE_GROUNDED,
            USAGE_CREDIT_ACTIONS,
            log_event,
            memories_with_action,
        )
        from memee.storage.brains import active_brain
        from memee.storage.models import Memory
        from memee.storage.staging import active_memories

        if not (_outcome_learning_enabled() and _usage_learning_enabled()):
            return receipt

        events = parse_tool_events(path)
        if not events:
            return receipt
        shown = _memories_shown_via_tools(session, events)
        if not shown:
            return receipt
        matched = _find_tool_grounded_matches(turns, shown)
        if not matched:
            return receipt

        excluded = {m for m in (exclude_memory_ids or ()) if m}
        session_key = (session_id or "").strip()[:255]
        if session_key:
            excluded |= memories_with_action(
                session, USAGE_CREDIT_ACTIONS, actor_session=session_key,
            )
        # Behavioural support is independent of the usage-credit dedupe above
        # (its own ledger enforces once per memory per project per day), but
        # skips anything the stronger citation path already confirmed.
        behavioural_ids = [
            m for m in matched if m not in set(exclude_memory_ids or ())
        ]
        candidate_ids = [m for m in matched if m not in excluded]
        if not candidate_ids and not behavioural_ids:
            return receipt

        rows = active_brain(
            active_memories(session.query(Memory).filter(
                Memory.id.in_(set(candidate_ids) | set(behavioural_ids))
            ))
        ).all()
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        try:
            from memee.engine import behavioral

            if (
                behavioural_ids
                and behavioral.behavioral_enabled()
                and behavioral.session_corroborated(session, session_key)
            ):
                pkey = behavioral.project_key(session, project)
                by_id = {m.id: m for m in rows}
                behavioral.support_many(
                    session,
                    [by_id[i] for i in behavioural_ids if i in by_id],
                    source=behavioral.SOURCE_TOOL_GROUNDED,
                    project_key_=pkey, session_key=session_key,
                )
                session.commit()
        except Exception as exc:  # pragma: no cover — a nudge, not a hook failure
            logger.debug("transcript: behavioural support failed: %s", exc)
        rows = [m for m in rows if m.id in set(candidate_ids)]
        cap = max_per_session()
        for mem in rows:
            if receipt["credited"] >= cap:
                break
            if mem.deprecated_at is not None:
                continue
            credit_usage(mem, now)
            # ``usage_grounded``, not ``validate_implicit``: looked up and then
            # referred back to is proven use, and ``memee adoption`` must be
            # able to tell it from the blanket outcome credit. Signed by the
            # agent whose transcript shows the use, so it attributes per agent.
            log_event(
                session, ACTION_USAGE_GROUNDED, mem,
                actor_agent=agent or "transcript", actor_session=session_key,
            )
            receipt["memories"].append(mem.id)
            receipt["titles"].append(mem.title)
            receipt["credited"] += 1

        if receipt["credited"]:
            session.commit()
        return receipt
    except Exception as exc:  # pragma: no cover — a nudge is never worth a hook
        logger.debug("transcript: tool-grounded usage credit failed: %s", exc)
        try:
            session.rollback()
        except Exception:
            pass
        return {"credited": 0, "memories": [], "titles": []}


# ── Candidate extraction ────────────────────────────────────────────────


# A correction aimed at what the agent just did. Narrower than
# ``_CORRECTION``: no "always" (an instruction, not a rebuke) and no "musíš".
_CONTRA_CORRECTION = re.compile(
    r"(?:^|\W)(?:no,|ne,|nope\b|wrong\b|incorrect\b|that'?s not\b"
    r"|špatn|nefunguje\b|to není\b|má být\b)",
    re.IGNORECASE,
)


def credit_correction_contra(
    session: Session,
    path,
    turns: list[Turn],
    *,
    session_id: str = "",
    project: str = "",
    lookback_minutes: int | None = None,
) -> dict:
    """Fractional negative evidence for a memory the agent had just applied
    when the user corrected it.

    "Applied" is strict: the assistant turn *immediately before* the
    correcting user turn cites the memory (``[mem:xxxx]``), quotes a
    substantial run of its title (a title the transcript shows being looked
    up via ``memory_get`` / ``get_briefing`` earlier), or - since agents
    almost never cite - is about the same thing as a memory this session's
    briefings showed (>= ``behavioral.MIN_APPLIED_OVERLAP`` shared
    informative terms with its title + tags). A correction elsewhere in the
    conversation says nothing about a memory. Never raises.
    """
    receipt: dict = {"contra": 0, "memories": []}
    try:
        from memee.engine import behavioral
        from memee.engine.citations import resolve
        from memee.engine.outcome import _outcome_learning_enabled
        from memee.engine.telemetry import _usage_learning_enabled
        from memee.storage.brains import active_brain
        from memee.storage.models import Memory
        from memee.storage.staging import active_memories

        if not (
            behavioral.behavioral_enabled() and _outcome_learning_enabled()
            and _usage_learning_enabled()
        ):
            return receipt

        shown: dict[str, tuple[str, str, int]] = {}
        try:
            events = parse_tool_events(path)
            if events:
                shown = _memories_shown_via_tools(session, events)
        except Exception:  # pragma: no cover
            shown = {}

        skey = (session_id or "").strip()[:255]
        shown_rows: list = []
        try:
            from memee.engine.outcome import _is_always_shown, window_minutes

            sid_ids = behavioral.shown_memory_ids(
                session, skey, window_minutes=window_minutes(),
                lookback_minutes=lookback_minutes,
            ) if skey else []
            if sid_ids:
                shown_rows = [
                    m for m in active_brain(active_memories(
                        session.query(Memory).filter(Memory.id.in_(sid_ids))
                    )).all()
                    if m.deprecated_at is None and not _is_always_shown(m)
                ]
        except Exception:  # pragma: no cover
            shown_rows = []

        hit: dict[str, None] = {}
        for i, turn in enumerate(turns):
            if turn.role != "user" or i == 0:
                continue
            prev = turns[i - 1]
            if prev.role != "assistant" or not prev.text:
                continue
            if len(turn.text) > MAX_CORRECTION_CHARS:
                continue
            head = turn.text[:MAX_MARKER_OFFSET]
            if not (_CONTRA_CORRECTION.search(head) or _PROHIBITION.search(head)):
                continue
            low = prev.text.lower()
            for h in {m.lower() for m in _CITE_RE.findall(prev.text)}:
                mem = resolve(session, h)
                if mem is not None:
                    hit[mem.id] = None
            for mem_id, (_h, title, first_idx) in shown.items():
                if first_idx >= prev.index:
                    continue
                norm = re.sub(r"\s+", " ", (title or "").strip().lower())
                if len(norm) >= _TITLE_QUOTE_MIN_CHARS and norm in low:
                    hit[mem_id] = None
            for mem in shown_rows:
                if behavioral.applied_overlap(mem, prev.text) >= (
                    behavioral.MIN_APPLIED_OVERLAP
                ):
                    hit[mem.id] = None
        if not hit:
            return receipt

        pkey = behavioral.project_key(session, project)
        rows = active_brain(
            active_memories(session.query(Memory).filter(Memory.id.in_(list(hit))))
        ).all()
        for mem in rows:
            if mem.deprecated_at is not None:
                continue
            if behavioral.record_contra(
                session, mem, source=behavioral.SOURCE_CORRECTION,
                project_key_=pkey, session_key=skey,
            ):
                receipt["contra"] += 1
                receipt["memories"].append(mem.id)
        if receipt["contra"]:
            session.commit()
        return receipt
    except Exception as exc:  # pragma: no cover
        logger.debug("transcript: correction contra failed: %s", exc)
        try:
            session.rollback()
        except Exception:
            pass
        return {"contra": 0, "memories": []}


@dataclass
class Candidate:
    """One thing the transcript might have taught. The gate decides."""

    kind: str  # "memory" | "context"
    title: str
    content: str
    heuristic: str  # "correction" | "marker" | "handoff"
    memory_type: str = "lesson"
    tags: list[str] = field(default_factory=list)


def _title_from(text: str, fallback: str = "") -> str:
    """First sentence of ``text``, trimmed to a title-shaped string."""
    head = re.split(r"(?<=[.!?…])\s|\n", (text or "").strip(), maxsplit=1)[0]
    head = re.sub(r"^[\s>*#-]+", "", head).strip(" .:-—")
    head = re.sub(r"\s+", " ", head)
    if len(head) > MAX_TITLE:
        head = head[: MAX_TITLE - 1].rsplit(" ", 1)[0] + "…"
    return head or fallback


def _usable_title(title: str) -> bool:
    """A candidate title must be ≥10 chars *and* carry a real word.

    The length gate alone lets a run of punctuation ("--- >>> ...") through;
    a title with no word character has nothing for the dedup fingerprint or
    the router to key on, so we reject the candidate rather than mint a
    titleless memory (plan #6).
    """
    return len(title) >= 10 and bool(re.search(r"\w", title))


def extract_candidates(turns: list[Turn], *, project: str = "") -> list[Candidate]:
    """Run the three heuristics over parsed turns."""
    candidates: list[Candidate] = []

    last_assistant = ""
    for i, turn in enumerate(turns):
        # Stop scanning once we already have enough — the final slice caps at
        # MAX_CANDIDATES anyway, and a 50k-turn transcript shouldn't keep
        # running the heuristics after the budget is spent (plan #7).
        if len(candidates) >= MAX_CANDIDATES:
            break
        if turn.role == "assistant":
            last_assistant = turn.text
            continue
        if turn.role != "user":
            continue

        # (c) Explicit marker wins over the correction heuristic — the
        # operator said "store this", so we do not re-interpret it.
        marker = _MARKER.search(turn.text)
        if marker:
            body = turn.text[marker.end():].strip(" :—-\n")
            # "remember THIS" almost always points at what the AGENT just said
            # (an analysis, a plan), not at the few words after the marker. When
            # the post-marker text is a thin reference ("this", "the analysis
            # above"), save the assistant's prior turn — the thing being kept.
            if len(body) < _MARKER_MIN_BODY and last_assistant.strip():
                body = last_assistant.strip()
            elif not body:
                body = turn.text
            content = body[:MAX_ASSISTANT_EXCERPT]
            title = _title_from(body)
            # A one-sentence rule ("always pin versions") has no internal break,
            # so _title_from returns the whole body → title == content → the
            # quality gate rejects it ("must add info beyond the title"). The
            # user EXPLICITLY asked to store it, so keep the rule as content and
            # give it a distinct label rather than dropping their instruction.
            if title.strip().lower() == content.strip().lower():
                title = f"Remember: {title}"[:MAX_TITLE]
            if _usable_title(title):
                candidates.append(Candidate(
                    kind="memory",
                    title=title,
                    content=content,
                    heuristic="marker",
                    memory_type="lesson",
                    tags=infer_tags(body, project=project),
                ))
            continue

        # (a) Correction + the assistant turn that answered it.
        if len(turn.text) > MAX_CORRECTION_CHARS:
            continue
        # A correction corrects *something*: there has to be an assistant
        # turn before it. The opening instruction of a session ("Just say hi.
        # Do nothing else.") carries the same prohibitive words and minted a
        # 40 %-confidence anti-pattern out of a two-turn smoke test.
        if not last_assistant.strip():
            continue
        head = turn.text[:MAX_MARKER_OFFSET]
        prohibition = bool(_PROHIBITION.search(head))
        if not (prohibition or _CORRECTION.search(head)):
            continue
        reply = ""
        # islice over the tail instead of ``turns[i+1:]`` — the slice copied
        # the remaining list on every corrective user turn, making extraction
        # O(n²) on a large transcript (plan #7).
        for later in islice(turns, i + 1, None):
            if later.role == "assistant":
                reply = later.text
                break
        user_excerpt = turn.text[:MAX_USER_EXCERPT]
        title = _title_from(user_excerpt)
        if not _usable_title(title):
            continue
        content = (
            f"Correction raised during the session:\n{user_excerpt}\n\n"
            f"What the agent did in response:\n"
            f"{reply[:MAX_ASSISTANT_EXCERPT] or '(no reply recorded)'}"
        )
        # A corrective *chat message* ("proc dela tolik malo fps?", "mrkni na
        # screen, nejaka chyba") matches the marker words just as well as a
        # real rule does, and quoting it verbatim does not turn it into one.
        # Only a correction that states its reason is a candidate lesson.
        from memee.engine.stage_auto import junk_reason

        if junk_reason(
            title, content, "anti_pattern" if prohibition else "lesson",
        ):
            continue
        candidates.append(Candidate(
            kind="memory",
            title=title,
            content=content,
            heuristic="correction",
            memory_type="anti_pattern" if prohibition else "lesson",
            tags=infer_tags(user_excerpt + " " + reply[:400], project=project),
        ))

    # (b) Handoff: the last assistant turn, only if it reads unfinished.
    for turn in reversed(turns):
        if turn.role != "assistant":
            continue
        if _NEXT_STEPS.search(turn.text):
            title = _title_from(turn.text, fallback="Unfinished session handoff")
            if len(title) < 10:
                title = "Unfinished session handoff"
            candidates.append(Candidate(
                kind="context",
                title=title,
                content=turn.text[:MAX_CONTEXT_BODY],
                heuristic="handoff",
            ))
        break

    return candidates[:MAX_CANDIDATES]


# ── Writing candidates ──────────────────────────────────────────────────


def record_candidate(
    session: Session,
    candidate: Candidate,
    *,
    project: str = "",
    agent: str = "",
    session_id: str = "",
    client: str = "",
    source: str = "llm",
    commit: bool = True,
    staged: bool = False,
) -> dict:
    """Push one memory candidate through the quality gate and store it.

    ``staged=True`` creates the memory in the staging pen instead of
    circulation (``memee stage list`` / ``memee stage auto``); the verdict
    then reads ``staged``. Regex-mined corrections use it: now that the LLM
    extractor exists, a heuristic guess is a draft, never knowledge.

    Returns a verdict dict — ``recorded`` / ``merged`` / ``flagged`` /
    ``rejected`` — mirroring the shape ``memory_record`` returns over
    MCP, so the CLI, the MCP tools and the diff miner all report the
    same words for the same outcome.
    """
    from memee.engine.quality_gate import (
        flag_contradictions,
        merge_duplicate,
        run_quality_gate,
    )
    from memee.engine.tag_index import sync_memory_tags
    from memee.provenance import stamp
    from memee.redaction import redact_secrets
    from memee.storage.audit import ACTION_RECORD, log_event
    from memee.storage.models import (
        AntiPattern,
        Memory,
        ProjectMemory,
    )
    from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED

    # Redact untrusted transcript text before it touches the DB (plan #8) —
    # a leaked key mined from a conversation must not become a stored memory
    # that the router, packs, or the CMAM bridge later re-export.
    title = redact_secrets(candidate.title)
    content = redact_secrets(candidate.content)

    gate = run_quality_gate(
        session,
        title,
        content,
        candidate.tags,
        candidate.memory_type,
        source=source,
    )

    if not gate.accepted and gate.merged:
        existing = session.get(Memory, gate.merged_id)
        if existing is not None:
            merge_duplicate(
                session, existing, content, candidate.tags,
                new_title=title, similarity=gate.dedup_similarity,
            )
            if commit:
                session.commit()
            return {
                "status": "merged",
                "heuristic": candidate.heuristic,
                "memory_id": existing.id,
                "title": existing.title,
            }

    if not gate.accepted and gate.flagged:
        return {
            "status": "flagged",
            "heuristic": candidate.heuristic,
            "title": title,
            "issues": list(gate.issues),
        }

    if not gate.accepted:
        return {
            "status": "rejected",
            "heuristic": candidate.heuristic,
            "title": title,
            "issues": list(gate.issues),
        }

    memory = Memory(
        type=candidate.memory_type,
        title=title,
        content=content,
        tags=list(candidate.tags),
        confidence_score=gate.initial_confidence,
        source_type=gate.source_type,
        quality_score=gate.quality_score,
        status=STATUS_STAGED if staged else STATUS_ACTIVE,
    )
    stamp(memory, agent=agent, session=session_id, default_agent="session-learn")
    # F4: this is the AUTOMATIC SessionEnd path — no human chose to store this,
    # so a personal fact mined from an employee's conversation must not land on a
    # Pro brain whose policy forbids the personal realm. Classify then gate before
    # anything (tags/antipattern) is attached. Fail-open on the personal edition.
    from memee import plugins

    plugins.classify_memory(memory)
    allowed, reason = plugins.check_write_allowed(memory, session)
    if not allowed:
        return {
            "status": "rejected", "heuristic": candidate.heuristic,
            "title": title, "issues": [reason or "realm not allowed by policy"],
        }
    session.add(memory)
    session.flush()
    sync_memory_tags(session, memory)
    flag_contradictions(session, memory)

    if candidate.memory_type == "anti_pattern":
        # A mined prohibition has no severity of its own — an operator
        # saying "don't do that" is not the same as declaring a critical
        # incident, and Layer 0 (critical + maturity ≥ tested) must not
        # inherit one for free.
        session.add(AntiPattern(
            memory_id=memory.id,
            severity="medium",
            trigger=title,
            consequence="Raised as a correction during a session; "
                        "consequence not yet recorded.",
            alternative="",
        ))

    if project:
        try:
            abs_path = str(Path(project).resolve())
        except OSError:
            abs_path = project
        from memee.storage.projects import project_at

        proj = project_at(session, abs_path)
        if proj is not None:
            session.add(ProjectMemory(project_id=proj.id, memory_id=memory.id))
            from memee.team import recorded_in

            recorded_in(memory, proj.id)

    log_event(session, ACTION_RECORD, memory, actor_agent=agent,
              actor_session=session_id, client=client)

    if commit:
        session.commit()
    return {
        "status": "staged" if staged else "recorded",
        "heuristic": candidate.heuristic,
        "memory_id": memory.id,
        "type": memory.type,
        "title": memory.title,
    }


# ── The session episode ─────────────────────────────────────────────────
#
# A timeline nobody types into stays empty. Every finished session already
# *is* an episode — it has a task, a wrap-up, a project and a date — so the
# SessionEnd miner mints exactly one, alongside whatever knowledge it
# distilled. The rules below are all about not minting garbage:
#
#   * triviality — a `memee --help` session is not an event worth a row;
#   * idempotency — the hook can fire twice on the same transcript, and a
#     duplicated timeline is worse than an empty one;
#   * harness output — never the title (parse_transcript already drops it,
#     the substantive-turn floor catches the leftovers).
#
# Realm is *not* forced: `record_episode` classifies personal-defaulting, so
# a session about a hotel booking lands personal and a session about this
# repo lands project. Forcing `professional` here would quietly file private
# conversations as work knowledge.

MIN_EPISODE_USER_TURNS = 2
MIN_EPISODE_PROSE_CHARS = 200
# A turn shorter than this ("ok", "yes", "thanks") is an acknowledgement,
# not a task statement — it cannot be the session's title and does not count
# towards the substantive-turn floor.
MIN_SUBSTANTIVE_CHARS = 20
MAX_EPISODE_TITLE = 120
MAX_EPISODE_SUMMARY = 600
# The idempotency check is a *query* — ``refs`` is a JSON/TEXT column, so
# ``cast(refs, String) LIKE '%"<marker>"%'`` narrows it in SQL on both SQLite
# and Postgres and the marker is then verified properly in Python. The old
# "scan the newest 200 rows" version silently stopped protecting once 200
# episodes had been recorded since: re-mining an older transcript duplicated
# it. The bound below survives only as a safety net on the LIKE's matches.
_EPISODE_LOOKBACK = 200

# How much of the conversation the realm classifier reads. Bounded so a 20 MB
# transcript does not become a 20 MB regex scan, but far past the
# title+summary the classifier used to see.
MAX_REALM_SCAN_CHARS = 20_000

_SESSION_REF_TYPE = "session"


def auto_episodes_enabled() -> bool:
    """``MEMEE_AUTO_EPISODES=0`` (or ``false``/``no``) is the kill switch."""
    raw = os.environ.get("MEMEE_AUTO_EPISODES")
    if raw is None:
        return True
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _substantive(turns: list[Turn], role: str) -> list[Turn]:
    """Turns of ``role`` long enough to be conversation rather than an ack."""
    return [
        t for t in turns
        if t.role == role and len(t.text.strip()) >= MIN_SUBSTANTIVE_CHARS
    ]


def _trim(text: str, limit: int) -> str:
    """Collapse whitespace and cut on a word boundary with an ellipsis."""
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:—-") + "…"


_PLACEHOLDER = re.compile(r"\[(?:image|pasted)\b[^\]\n]*\]?", re.IGNORECASE)


def _episode_title(user_turns: list[Turn]) -> str:
    """The first line of the first messages that says something: not an image
    placeholder, not a bare heading above the actual text."""
    heading = ""
    for turn in user_turns[:3]:
        for line in _PLACEHOLDER.sub(" ", turn.text).splitlines():
            title = _trim(_title_from(line), MAX_EPISODE_TITLE)
            if not _usable_episode_title(title):
                continue
            if " " in title and not line.lstrip().startswith("#"):
                return title
            heading = heading or title
    return heading


def _usable_episode_title(title: str) -> bool:
    r"""An episode title needs length, a word character, *and* a letter.

    ``_usable_title`` (the candidate gate) accepts anything with a ``\w``,
    which includes a bare digit run — and a timeline row titled ``4830294831``
    is as useless as one titled ``-----`` or ``🎉🎉🎉…``. Emoji and punctuation
    are not word characters and a digit run has no letter, so all three fall
    back to ``Session in <project>``.
    """
    return _usable_title(title) and bool(re.search(r"[^\W\d_]", title))


def _realm_scan_text(turns: list[Turn], *, title: str = "", summary: str = "") -> str:
    """The prose the realm classifier reads: the WHOLE substantive session.

    Classifying from ``title + summary`` (the first user turn and the last
    assistant turn, ≤720 chars) missed everything said in between: a session
    that opened and closed on neutral text but carried 1.4 KB of family /
    health / holiday content in the middle was filed ``project`` and shown in
    the default timeline, the persona, and — on a Pro brain with the personal
    realm disabled — written at all. Harness output is already stripped by
    ``parse_transcript``; acknowledgements are below the substantive floor.
    """
    parts: list[str] = [p for p in (title, summary) if p]
    budget = MAX_REALM_SCAN_CHARS - sum(len(p) for p in parts)
    for turn in turns:
        if budget <= 0:
            break
        text = (turn.text or "").strip()
        if len(text) < MIN_SUBSTANTIVE_CHARS:
            continue
        parts.append(text[:budget])
        budget -= len(text)
    return "\n".join(parts)


def _episode_occurred_at(turns: list[Turn]):
    """The transcript's last usable timestamp, else now.

    Claude Code stamps each entry ISO-8601 (``…Z``). A missing or unparsable
    stamp is normal for hand-written or third-party transcripts, so this
    never raises — it just falls back to the wall clock.
    """
    from datetime import datetime, timezone

    for turn in reversed(turns):
        raw = (turn.timestamp or "").strip()
        if not raw:
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    return datetime.now(timezone.utc)


def _episode_marker(session_id: str, path) -> str:
    """The stable id an episode is deduped on.

    The session id when the transcript declares one; otherwise the transcript
    path, which is just as stable for a re-run of the same hook.
    """
    sid = (session_id or "").strip()
    return sid or f"transcript:{Path(path)}"


def _like_escape(raw: str) -> str:
    """Escape LIKE metacharacters. A transcript path can contain ``_``."""
    out = raw.replace("\\", "\\\\")
    return out.replace("%", "\\%").replace("_", "\\_")


def _episode_exists(session: Session, marker: str) -> bool:
    """Has this session already been recorded as an episode?

    Pushed into SQL: the serialized ``refs`` JSON is matched with LIKE on the
    quoted marker (portable across SQLite and Postgres), and the handful of
    rows that come back are then verified structurally — the LIKE only proves
    the string appears somewhere in the JSON, not that it is a ``session``
    ref's id. Brain-scoped like every other read.
    """
    from sqlalchemy import String, cast

    from memee.engine.episodes import _brain_clause
    from memee.storage.models import Episode

    pattern = f'%"{_like_escape(marker)}"%'
    rows = (
        session.query(Episode)
        .filter(_brain_clause())
        .filter(cast(Episode.refs, String).like(pattern, escape="\\"))
        .order_by(Episode.created_at.desc())
        .limit(_EPISODE_LOOKBACK)
        .all()
    )
    for row in rows:
        for ref in row.refs or []:
            if not isinstance(ref, dict):
                continue
            if ref.get("type") == _SESSION_REF_TYPE and ref.get("id") == marker:
                return True
    return False


def record_session_episode(
    session: Session,
    turns: list[Turn],
    *,
    path="",
    project: str = "",
    agent: str = "",
    session_id: str = "",
    report: dict | None = None,
):
    """Mint one ``Episode`` summarising a finished session, or return ``None``.

    Returns ``None`` (never raises) when the session is trivial, already
    recorded, disabled by ``MEMEE_AUTO_EPISODES=0``, or refused by
    ``record_episode`` (hard blocklist / realm policy) — the SessionEnd hook
    must survive every one of those.
    """
    from memee.engine.episodes import record_episode

    if not auto_episodes_enabled():
        return None

    user_turns = _substantive(turns, "user")
    assistant_turns = _substantive(turns, "assistant")
    prose = sum(len(t.text) for t in turns)
    if len(user_turns) < MIN_EPISODE_USER_TURNS or prose < MIN_EPISODE_PROSE_CHARS:
        return None

    marker = _episode_marker(session_id, path)
    try:
        if _episode_exists(session, marker):
            return None
    except Exception as exc:  # pragma: no cover — a read failure never blocks
        logger.debug("episode idempotency check failed: %s", exc)

    project_name = Path(project).name if project else ""
    fallback = f"Session in {project_name}" if project_name else "Agent session"
    title = _episode_title(user_turns) or fallback

    summary = (
        _trim(assistant_turns[-1].text, MAX_EPISODE_SUMMARY)
        if assistant_turns else ""
    )

    if report is None:
        report = {}
    refs: list[dict] = [{"type": _SESSION_REF_TYPE, "id": marker}]
    notes: list[str] = []
    recorded = (
        int(report.get("recorded", 0) or 0)
        + int(report.get("staged", 0) or 0)
        + int(report.get("merged", 0) or 0)
    )
    if recorded:
        notes.append(f"{recorded} memor{'y' if recorded == 1 else 'ies'} recorded")
    for detail in report.get("details") or []:
        if isinstance(detail, dict) and detail.get("status") == "context":
            ctx_id = str(detail.get("context_id") or "")
            if ctx_id:
                refs.append({"type": "context", "id": ctx_id})
                notes.append(f"unfinished work parked as [ctx:{ctx_id[:8]}]")
    if notes:
        note = "Session write-back: " + "; ".join(notes) + "."
        summary = f"{summary}\n\n{note}" if summary else note

    # Realm: an agent session tied to a working directory is "what they're on
    # now" — the PROJECT realm — unless its content carries a positive
    # personal-life signal (holiday, family, home…), in which case it is a
    # personal event and stays personal. record_episode's own default flips
    # "no signal" to personal (right for a hand-written diary entry), but for a
    # coding session that hid every auto-minted episode from the persona's
    # "now" / voice sections by default — which is exactly what they exist to
    # feed.
    #
    # Read from the WHOLE session, not title+summary: the personal part of a
    # conversation is usually in the middle of it.
    from memee.engine.episodes import classify_event_realm

    realm = classify_event_realm(
        _realm_scan_text(turns, title=title, summary=summary)
    )

    try:
        return record_episode(
            session,
            title,
            summary,
            project=project or None,
            actor=agent,
            occurred_at=_episode_occurred_at(turns),
            refs=refs,
            realm=realm,
            actor_session=session_id,
        )
    except Exception as exc:
        # Hard blocklist, realm policy, or a storage failure. The hook's
        # contract outranks the episode: log it and carry on — but at WARNING,
        # and counted in the report. At INFO this was invisible twice over (the
        # root logger sits at WARNING, and ~/.memee/learn.log only ever sees
        # ``format_learn_report``), so a session silently dropped for a
        # false-positive secret match left no trace anywhere.
        logger.warning("session episode not recorded: %s", exc)
        if report is not None:
            report["episodes_refused"] = int(report.get("episodes_refused", 0)) + 1
        try:
            session.rollback()
        except Exception:  # pragma: no cover
            pass
        return None


def learn_from_transcript(
    session: Session,
    path,
    *,
    project: str = "",
    agent: str = "",
    session_id: str = "",
    client: str = "",
) -> dict:
    """Mine one transcript and write what survives the gate.

    Never raises for a missing or malformed transcript — this runs from a
    SessionEnd hook, where the only unacceptable outcome is a traceback in
    the operator's terminal.
    """
    from memee.engine.context_store import write_context

    report: dict = {
        "transcript": str(path),
        "turns": 0,
        "candidates": 0,
        "recorded": 0,
        "staged": 0,
        "merged": 0,
        "rejected": 0,
        "flagged": 0,
        "contexts": 0,
        "cited": 0,
        "usage_credited": 0,
        "episodes": 0,
        "episodes_refused": 0,
        "details": [],
    }

    from memee.engine.session_llm import excluded_session_dir

    # A path the user excluded teaches nothing at all; a session in a temp dir
    # may hold a "remember this", but it is not an event of anyone's day.
    skipped = excluded_session_dir(project)
    if skipped.startswith("exclude:"):
        report["excluded"] = skipped
        return report

    turns = parse_transcript(path)
    report["turns"] = len(turns)
    if not turns:
        return report

    if not session_id:
        session_id = transcript_session_id(path)

    candidates = extract_candidates(turns, project=project)
    report["candidates"] = len(candidates)

    for candidate in candidates:
        if candidate.kind == "context":
            try:
                blob = write_context(
                    session,
                    candidate.title,
                    candidate.content,
                    project=project,
                    agent=agent,
                    client=client,
                    session_id=session_id,
                )
            except ValueError as exc:
                report["details"].append({
                    "status": "rejected", "heuristic": candidate.heuristic,
                    "title": candidate.title, "issues": [str(exc)],
                })
                report["rejected"] += 1
                continue
            report["contexts"] += 1
            report["details"].append({
                "status": "context", "heuristic": candidate.heuristic,
                "context_id": blob.id, "title": blob.title,
            })
            continue

        # An explicit "remember this" is the operator's own instruction and
        # goes live; a correction is a heuristic guess, so it is a staged
        # draft (the LLM worker and ``memee stage auto`` decide later).
        verdict = record_candidate(
            session, candidate,
            project=project, agent=agent,
            session_id=session_id, client=client,
            staged=candidate.heuristic != "marker",
        )
        report["details"].append(verdict)
        key = verdict.get("status", "rejected")
        if key in report:
            report[key] += 1

    # Implicit acceptance: a memory the agent CITED (`[mem:xxxx]`) in its own
    # output was used — the automatic "up" signal the flywheel needs without any
    # agent calling search_feedback. Confirms each cited memory (soft-validate +
    # credit the surfacing search), feeding both confidence and the passed-over
    # decay signal for the memories it saw but didn't cite.
    is_codex = bool(codex_meta(path))
    cited_count, cited_ids = _confirm_transcript_citations(
        session, parse_transcript(path, commentary=True) if is_codex else turns,
        session_id=session_id, own=recorded_here(path),
        # Name the client that cited it, so its use is not booked on the miner.
        agent=CODEX_AGENT if is_codex else agent,
    )
    report["cited"] = cited_count

    # Second, more conservative evidence source (usage-only, never
    # confidence): a memory the transcript shows was actually looked up via
    # ``memory_get``/``get_briefing`` AND THEN referenced later — see the
    # module comment above ``_TOOL_NAME_MEMORY_GET``. ``cited_ids`` is
    # excluded so a citation already confirmed above (the stronger,
    # confidence-touching path) is never credited twice through the weaker
    # one for the exact same evidence. Best-effort by construction —
    # ``credit_tool_grounded_usage`` never raises.
    usage = credit_tool_grounded_usage(
        session, path, turns,
        session_id=session_id, exclude_memory_ids=cited_ids,
        project=project, agent=agent,
    )
    report["usage_credited"] = usage.get("credited", 0)
    # The mirror image: the user corrected the agent right after it applied a
    # memory. Fractional, capped, ledgered — see ``engine/behavioral.py``.
    contra = credit_correction_contra(
        session, path, turns, session_id=session_id, project=project,
    )
    if contra.get("contra"):
        report["contra_credited"] = contra["contra"]
    for mem_id, title in zip(usage.get("memories", []), usage.get("titles", [])):
        report["details"].append({
            "status": "usage_credited", "heuristic": "tool-grounded",
            "memory_id": mem_id, "title": title,
        })

    # One episode per session — the timeline fills itself. Everything about
    # this is best-effort: a refusal (hard blocklist, realm policy) or a
    # storage failure must not sink a SessionEnd hook.
    try:
        episode = None if skipped else record_session_episode(
            session, turns,
            path=path, project=project, agent=agent,
            session_id=session_id, report=report,
        )
    except Exception as exc:  # pragma: no cover — belt and braces
        logger.warning("session episode failed: %s", exc)
        report["episodes_refused"] = int(report.get("episodes_refused", 0)) + 1
        episode = None
    if episode is not None:
        report["episodes"] = 1
        report["details"].append({
            "status": "episode", "heuristic": "episode",
            "episode_id": episode.id, "title": episode.title,
            "realm": episode.realm,
        })

    # Queue the session for LLM-based extraction (plan: session-llm worker).
    # Everything above is regex-only and free; an LLM call has no business
    # in this hook's 15s budget (a local endpoint can be down for minutes at
    # a time), so this only writes one cheap row — see
    # ``engine.session_llm`` for the worker (``memee learn --drain``) that
    # picks it up later. Best-effort and silent: a queueing failure costs
    # one session's worth of LLM extraction, never the hook itself.
    try:
        from memee.engine.session_llm import enqueue_session

        enqueue_session(
            session,
            session_id=session_id,
            transcript_path=str(path),
            cwd=project,
            project=project,
            agent=agent,
        )
    except Exception as exc:  # pragma: no cover — belt and braces
        logger.debug("session-llm enqueue failed: %s", exc)

    return report


_CITE_RE = re.compile(r"\[mem:([0-9a-fA-F]{6,32})\]")


def _is_echo(memory, stamp: str) -> bool:
    """Was this cited right after being recorded ("saved as [mem:…]")?"""
    from datetime import datetime, timezone

    if not stamp or memory.created_at is None:
        return False
    try:
        said = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    made = memory.created_at
    said, made = (
        d if d.tzinfo else d.replace(tzinfo=timezone.utc) for d in (said, made)
    )
    return (said - made).total_seconds() < CITATION_ECHO_SECONDS


_RECEIPT_RE = re.compile(
    r'memory_id[\\"\s:]+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})')


def recorded_here(path) -> set[str]:
    """Ids of memories this very conversation recorded, from the receipts in
    its tool results. An agent naming its own note is not a use of memory."""
    out: set[str] = set()
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "memory_id" in line and "recorded" in line:
                    out.update(_RECEIPT_RE.findall(line))
    except OSError:
        pass
    return out


def _confirm_transcript_citations(
    session: Session,
    turns: list["Turn"],
    *,
    own: set[str] | frozenset = frozenset(),
    session_id: str = "",
    agent: str = "",
) -> tuple[int, set[str]]:
    """Soft-confirm every memory the agent cited in an assistant turn.

    Deduped per session; best-effort — a resolve/confirm failure on one token
    never sinks the mine (this runs from a SessionEnd hook). Returns
    ``(confirmed_count, confirmed_memory_ids)`` — the id set lets
    :func:`credit_tool_grounded_usage` skip anything this stronger,
    confidence-touching path already credited, so the two never double-count
    the same citation.

    With a ``session_id``, a memory that already carries a ``validate_cited``
    row for that session is not confirmed again: the catch-up miner and a
    late SessionEnd can mine the same transcript twice, and one citation is
    one piece of evidence. It still lands in the returned id set, so the
    weaker tool-grounded path keeps deferring to it.
    """
    from memee.engine.citations import confirm_citation, resolve
    from memee.storage.audit import ACTION_VALIDATE_CITED, memories_with_action

    skey = (session_id or "").strip()[:255]
    already = (
        memories_with_action(session, (ACTION_VALIDATE_CITED,), actor_session=skey)
        if skey else set()
    )
    seen: set[str] = set()
    confirmed_ids: set[str] = set()
    confirmed_now = 0
    for turn in turns:
        if turn.role != "assistant" or not turn.text:
            continue
        for h in _CITE_RE.findall(turn.text):
            key = h.lower()
            if key in seen:
                continue
            seen.add(key)
            try:
                mem = resolve(session, key)
                if mem is not None and mem.id in own:
                    continue
                if mem is not None and _is_echo(mem, turn.timestamp):
                    seen.discard(key)  # a later citation may be a real use
                    continue
                if mem is not None:
                    if mem.id not in already:
                        confirm_citation(
                            session, mem,
                            note="cited in session (implicit acceptance)",
                            actor_agent=agent or "transcript",
                            actor_session=skey,
                        )
                        confirmed_now += 1
                    confirmed_ids.add(mem.id)
            except Exception:  # pragma: no cover — one bad token never sinks it
                continue
    return confirmed_now, confirmed_ids


def format_learn_report(report: dict) -> str:
    """One line for stderr: what was mined, what was kept, what was not."""
    cited = report.get("cited", 0)
    cited_str = f", {cited} cited" if cited else ""
    usage_credited = report.get("usage_credited", 0)
    usage_str = f", {usage_credited} usage-credited" if usage_credited else ""
    episodes = report.get("episodes", 0)
    episode_str = f", {episodes} episode" if episodes else ""
    refused = report.get("episodes_refused", 0)
    if refused:
        # Into ~/.memee/learn.log, which is the only place a SessionEnd hook's
        # operator ever looks — a refused episode has to be visible there.
        episode_str += f", {refused} episode refused"
    return (
        f"memee learn: transcript {report.get('turns', 0)} turns → "
        f"{report.get('candidates', 0)} candidates "
        f"({report.get('recorded', 0)} recorded, "
        f"{report.get('staged', 0)} staged, "
        f"{report.get('merged', 0)} merged, "
        f"{report.get('contexts', 0)} context, "
        f"{report.get('rejected', 0) + report.get('flagged', 0)} rejected"
        f"{cited_str}{usage_str}{episode_str})"
    )


# ── Catch-up miner ──────────────────────────────────────────────────────
#
# SessionEnd fires only on a clean exit. Closing the terminal window,
# Ctrl-C, a crash or a laptop sleep never triggers it — and on the real
# machine that was 57 of 61 transcripts in eight days: citations never
# confirmed, corrections never mined, no episode minted. The catch-up
# walks the transcripts on disk and mines the ones nobody handled.
#
# A small *registry* (``<db dir>/learn-registry.json``) remembers which
# file was mined at which content state (mtime + size), so a file is
# processed once per state. The quality gate's dedup and
# ``_episode_exists`` remain the backstop for a re-mine; the registry is
# the plan. Every write path — the hook, ``--transcript``, the catch-up —
# records into it, so the catch-up never re-mines what the hook saw.

REGISTRY_FILENAME = "learn-registry.json"
REGISTRY_VERSION = 1

# A transcript modified this recently belongs to a session that may still
# be running; SessionEnd (or the next catch-up) gets it later.
FRESH_TRANSCRIPT_SECONDS = 10 * 60

DEFAULT_CATCH_UP_MAX_FILES = 5
DEFAULT_CATCH_UP_BUDGET_SECONDS = 8.0


def registry_path() -> Path:
    """``<db dir>/learn-registry.json`` — next to ``memee.db``, honouring
    whatever ``config.settings.db_path`` currently points at."""
    from memee import config

    return Path(config.settings.db_path).parent / REGISTRY_FILENAME


def _empty_registry() -> dict:
    return {"version": REGISTRY_VERSION, "transcripts": {}}


def load_registry(path: Path | None = None) -> dict:
    """The registry, or an empty one. A corrupt file reads as empty: the
    worst case is one re-mine, which the gate and the episode marker dedup."""
    p = Path(path) if path is not None else registry_path()
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError:
        return _empty_registry()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return _empty_registry()
    if not isinstance(data, dict) or not isinstance(data.get("transcripts"), dict):
        return _empty_registry()
    data.setdefault("version", REGISTRY_VERSION)
    return data


def save_registry(registry: dict, path: Path | None = None) -> None:
    """Atomic write (tmp + ``os.replace``), mode 0600 — it lists every
    transcript path and session id on the machine."""
    p = Path(path) if path is not None else registry_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(registry, indent=1, sort_keys=True) + "\n",
                   encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:  # pragma: no cover — exotic filesystems
        pass
    os.replace(tmp, p)


def _registry_state(path: Path) -> tuple[float, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (round(st.st_mtime, 3), int(st.st_size))


def is_registered(registry: dict, path) -> bool:
    """True when ``path`` was mined at its *current* mtime + size."""
    entry = registry.get("transcripts", {}).get(str(Path(path)))
    if not isinstance(entry, dict):
        return False
    state = _registry_state(Path(path))
    if state is None:
        return False
    try:
        return (
            abs(float(entry.get("mtime", -1)) - state[0]) < 0.0015
            and int(entry.get("size", -1)) == state[1]
        )
    except (TypeError, ValueError):
        return False


def mark_transcript_mined(
    path,
    *,
    session_id: str = "",
    turns: int = 0,
    now=None,
    registry_file: Path | None = None,
) -> None:
    """Record that ``path`` was mined at its current content state.

    Best-effort and silent: a registry that cannot be written costs one
    re-mine later, never a failed hook.
    """
    from datetime import datetime, timezone

    try:
        p = Path(path)
        state = _registry_state(p)
        if state is None:
            return
        registry = load_registry(registry_file)
        stamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
        registry["transcripts"][str(p)] = {
            "mtime": state[0],
            "size": state[1],
            "session_id": str(session_id or "")[:255],
            "mined_at": stamp,
            "turns": int(turns),
        }
        save_registry(registry, registry_file)
    except Exception as exc:  # pragma: no cover — never sink the caller
        logger.warning("learn registry not updated for %s: %s", path, exc)


def default_transcript_root() -> Path:
    """Where Claude Code writes ``<slug>/<session>.jsonl``."""
    return Path.home() / ".claude" / "projects"


#: Codex rollouts older than this are history, not something catch-up missed.
CODEX_MAX_AGE_SECONDS = 14 * 86400


def codex_transcripts(root: Path | None = None) -> list[tuple[float, Path]]:
    """Recent Codex sessions a person took part in: ``(mtime, path)``.

    Subagents, reviewers and headless ``codex exec`` runs are left out; what
    they learned reaches the session that started them. ``MEMEE_LEARN_CODEX=0``
    switches this source off.
    """
    if os.environ.get("MEMEE_LEARN_CODEX", "1").strip().lower() in ("0", "false", "off"):
        return []
    base = root or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    cutoff = time.time() - CODEX_MAX_AGE_SECONDS
    found = []
    for path in base.glob("*/*/*/rollout-*.jsonl"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime < cutoff:
            continue
        meta = codex_meta(path)
        if meta.get("thread_source") == "user" and meta.get("source") in ("cli", "vscode"):
            found.append((mtime, path))
    return found


def discover_transcripts(root: Path | None = None) -> list[Path]:
    """Top-level session transcripts under ``root`` (default
    ``~/.claude/projects``), oldest-modified first.

    Same shape as the ``claude-code`` import adapter: one directory level
    down, ``*.jsonl`` only. Subagent transcripts live deeper
    (``<session>/subagents/…``) and are excluded by depth; older layouts
    that put ``agent-*.jsonl`` at the top level are excluded by name.
    """
    base = Path(root) if root is not None else default_transcript_root()
    # The default sweep covers Codex too; an explicit root means that root.
    found: list[tuple[float, Path]] = codex_transcripts() if root is None else []
    for p in base.glob("*/*.jsonl"):
        if p.name.startswith("agent-"):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        found.append((st.st_mtime, p))
    found.sort(key=lambda item: (item[0], str(item[1])))
    return [p for _, p in found]


def transcript_cwd(path) -> str:
    """The ``cwd`` the transcript declares in its first lines, or ``""``."""
    codex = codex_meta(path)
    if codex.get("cwd"):
        return str(codex["cwd"])[:1024]
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as fh:
            for _ in range(20):
                line = fh.readline()
                if not line:
                    break
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(entry, dict) and entry.get("cwd"):
                    return str(entry["cwd"])[:1024]
    except OSError:
        return ""
    return ""


def _human_age(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 86400)} d"


def catch_up(
    session: Session,
    *,
    max_files: int = DEFAULT_CATCH_UP_MAX_FILES,
    budget_seconds: float = DEFAULT_CATCH_UP_BUDGET_SECONDS,
    dry_run: bool = False,
    now=None,
    max_age_days: float | None = None,
    root: Path | None = None,
    registry_file: Path | None = None,
    agent: str = "",
    client: str = "",
    log=None,
) -> dict:
    """Mine the transcripts the SessionEnd hook never saw.

    Walks ``root`` oldest-first, skips what is fresh (modified within
    :data:`FRESH_TRANSCRIPT_SECONDS`), what the registry already holds at
    its current content state, and the live session (``CLAUDE_SESSION_ID``
    / ``MEMEE_SESSION``). Mines at most ``max_files`` of the rest through
    :func:`learn_from_transcript` — untouched, so citations, corrections,
    handoffs and the episode all land as they would from the hook — and
    stops when ``budget_seconds`` is spent: this runs from a SessionStart
    hook and must never make the operator wait.

    ``log`` is called with one line per mined file (the
    :func:`format_learn_report` line) and with every per-file failure; an
    exception inside one file never stops the loop. ``dry_run`` reads
    everything and writes nothing — no registry change, no DB row.
    """
    import time
    from datetime import datetime, timezone

    from memee.provenance import current_session

    now_dt = now or datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    started = time.monotonic()
    live_session = current_session()
    registry = load_registry(registry_file)
    entries = registry.setdefault("transcripts", {})

    report: dict = {
        "dry_run": bool(dry_run),
        "mined": [],
        "errors": [],
        "plan": [],
        "skipped_fresh": 0,
        "skipped_registered": 0,
        "skipped_live": 0,
        "remaining": 0,
        "registry_size": len(entries),
        "candidates": 0,
        "oldest_age_seconds": None,
        "budget_exhausted": False,
    }

    eligible: list[tuple[Path, float, str]] = []
    for path in discover_transcripts(root):
        try:
            st = path.stat()
        except OSError:
            continue
        age = now_ts - st.st_mtime
        item = {"path": str(path), "age": _human_age(age),
                "age_seconds": round(age, 1), "size": st.st_size}
        if age < FRESH_TRANSCRIPT_SECONDS:
            report["skipped_fresh"] += 1
            item["skip"] = "fresh"
            report["plan"].append(item)
            continue
        # ``max_age_days`` bounds the backlog: transcripts older than the
        # SessionEnd hook itself were already covered by the history import,
        # and re-mining a month of them from a hook is not a catch-up.
        if max_age_days is not None and age > max_age_days * 86400:
            report["skipped_old"] = report.get("skipped_old", 0) + 1
            item["skip"] = "older than window"
            report["plan"].append(item)
            continue
        if is_registered(registry, path):
            report["skipped_registered"] += 1
            item["skip"] = "registered"
            report["plan"].append(item)
            continue
        sid = transcript_session_id(path)
        if live_session and sid and sid == live_session:
            report["skipped_live"] += 1
            item["skip"] = "live session"
            report["plan"].append(item)
            continue
        item["session_id"] = sid
        report["plan"].append(item)
        eligible.append((path, age, sid))

    report["candidates"] = len(eligible)
    if eligible:
        report["oldest_age_seconds"] = round(eligible[0][1], 1)

    plan_by_path = {item["path"]: item for item in report["plan"]}
    mined_count = 0
    for path, age, sid in eligible:
        if mined_count >= max(0, int(max_files)):
            break
        if time.monotonic() - started >= float(budget_seconds):
            report["budget_exhausted"] = True
            break
        plan_item = plan_by_path.get(str(path))
        if dry_run:
            # Count turns so the plan is informative, write nothing.
            try:
                turns = len(parse_transcript(path))
            except Exception:  # pragma: no cover — parse is defensive
                turns = 0
            if plan_item is not None:
                plan_item["turns"] = turns
                plan_item["action"] = "mine"
            report["mined"].append({"path": str(path), "turns": turns,
                                    "session_id": sid})
            mined_count += 1
            continue
        try:
            file_report = learn_from_transcript(
                session, path,
                project=transcript_cwd(path),
                agent=agent or "session-learn",
                session_id=sid,
                client=client,
            )
            line = format_learn_report(file_report)
            if log is not None:
                log(f"catch-up {path.name}: {line}")
            mark_transcript_mined(
                path, session_id=sid,
                turns=int(file_report.get("turns", 0)),
                now=now_dt, registry_file=registry_file,
            )
            if plan_item is not None:
                plan_item["turns"] = file_report.get("turns", 0)
                plan_item["action"] = "mined"
            report["mined"].append({
                "path": str(path), "session_id": sid,
                "turns": file_report.get("turns", 0),
                "recorded": file_report.get("recorded", 0),
                "contexts": file_report.get("contexts", 0),
                "cited": file_report.get("cited", 0),
                "episodes": file_report.get("episodes", 0),
            })
        except Exception as exc:  # one bad transcript never stops the loop
            try:
                session.rollback()
            except Exception:  # pragma: no cover
                pass
            msg = f"catch-up {path.name}: {type(exc).__name__}: {exc}"
            report["errors"].append({"path": str(path), "error": msg})
            if plan_item is not None:
                plan_item["action"] = "error"
            if log is not None:
                log(msg)
        mined_count += 1

    report["remaining"] = max(0, len(eligible) - mined_count)
    if not dry_run:
        report["registry_size"] = len(
            load_registry(registry_file).get("transcripts", {})
        )
        if log is not None:
            log(format_catch_up_report(report))
    return report


def format_catch_up_report(report: dict) -> str:
    """The one summary line for ``~/.memee/learn.log``."""
    mined = len(report.get("mined", []))
    errors = len(report.get("errors", []))
    err_str = f", {errors} failed" if errors else ""
    return (
        f"catch-up: {mined} mined{err_str}, "
        f"{report.get('skipped_fresh', 0)} skipped (fresh), "
        f"{report.get('remaining', 0)} remaining"
    )


def format_catch_up_plan(report: dict) -> str:
    """The human ``--dry-run`` view: a summary line plus one line per file."""
    mined = len(report.get("mined", []))
    oldest = report.get("oldest_age_seconds")
    oldest_str = f" (oldest {_human_age(oldest)})" if oldest is not None else ""
    head = (
        f"{mined} transcript{'s' if mined != 1 else ''} to mine{oldest_str}"
        f" · {report.get('skipped_fresh', 0)} fresh skipped"
        f" · registry {report.get('registry_size', 0)} files"
    )
    remaining = report.get("remaining", 0)
    if remaining:
        head += f" · {remaining} remaining after this run"
    lines = [head]
    for item in report.get("plan", []):
        name = Path(item["path"]).name
        if item.get("skip"):
            lines.append(f"  - {name}  {item['age']}  skipped: {item['skip']}")
        elif item.get("action") == "mine":
            lines.append(f"  + {name}  {item['age']}  {item.get('turns', 0)} turns")
        else:
            lines.append(f"  · {name}  {item['age']}  queued")
    return "\n".join(lines)
