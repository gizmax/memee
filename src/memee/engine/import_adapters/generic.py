"""Generic notes / JSON adapter.

The catch-all on-ramp: a folder of ``.md`` / ``.txt`` / ``.json`` files, one
conversation per file. Prose files become a single user turn (the note is
what the user "said"); JSON files are parsed tolerantly — if they look like a
list of messages we thread them, otherwise the whole thing is stringified
into one turn. Anything unreadable is skipped, never fatal.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from memee.engine.import_history import Conversation, Turn

logger = logging.getLogger(__name__)

_TEXT_SUFFIXES = {".md", ".markdown", ".txt", ".text", ".rst"}
_JSON_SUFFIXES = {".json", ".jsonl"}
_ROLE_KEYS = ("role", "sender", "author", "from")
_TEXT_KEYS = ("text", "content", "message", "body")


def _mtime(p: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def _title_from_text(text: str, fallback: str) -> str:
    for line in text.splitlines():
        line = line.lstrip("#>*-  ").strip()
        if len(line) >= 3:
            return line[:120]
    return fallback


def _norm_role(value) -> str:
    v = str(value or "").strip().lower()
    if v in ("assistant", "ai", "claude", "bot", "model", "gpt"):
        return "assistant"
    return "user"


def _turns_from_json(data) -> list[Turn]:
    """Best-effort turns from arbitrary JSON."""
    # A list that looks like messages.
    if isinstance(data, list) and data and isinstance(data[0], dict):
        turns: list[Turn] = []
        for msg in data:
            if not isinstance(msg, dict):
                continue
            text = ""
            for k in _TEXT_KEYS:
                val = msg.get(k)
                if isinstance(val, str) and val.strip():
                    text = val
                    break
            if not text:
                continue
            role = "user"
            for k in _ROLE_KEYS:
                if msg.get(k):
                    role = _norm_role(msg.get(k))
                    break
            turns.append(Turn(role=role, text=text, ts=None))
        if turns:
            return turns
    # Anything else: stringify into one user turn.
    try:
        blob = json.dumps(data, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        blob = str(data)
    return [Turn(role="user", text=blob, ts=None)]


def _parse_file(p: Path, index: int) -> Conversation | None:
    suffix = p.suffix.lower()
    try:
        if suffix == ".jsonl":
            # JSONL is one JSON object per line — parsing the whole file with a
            # single json.loads fails on line 2 and silently dropped the entire
            # (multi-turn) conversation. Parse per line, like every other JSONL
            # reader in the codebase; a single bad line is skipped, not the file.
            objs = []
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    objs.append(json.loads(line))
                except (json.JSONDecodeError, ValueError):
                    continue
            turns = _turns_from_json(objs)
            title = p.stem
        elif suffix in _JSON_SUFFIXES:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            turns = _turns_from_json(data)
            title = p.stem
        elif suffix in _TEXT_SUFFIXES:
            text = p.read_text(encoding="utf-8", errors="replace").strip()
            if not text:
                return None
            turns = [Turn(role="user", text=text, ts=None)]
            title = _title_from_text(text, p.stem)
        else:
            return None
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        logger.warning("generic import: skipping %s (%s)", p, exc)
        return None

    if not turns:
        return None
    return Conversation(
        id=str(p.name or f"generic-{index}"),
        title=title,
        started_at=_mtime(p),
        turns=turns,
    )


def load(path: str | None) -> list[Conversation]:
    """Load a folder (or single file) of notes / JSON into conversations."""
    if not path:
        raise ValueError("generic import needs a path to a folder or file")
    root = Path(path).expanduser()
    if root.is_file():
        files = [root]
    elif root.is_dir():
        files = sorted(
            f for f in root.rglob("*")
            if f.is_file() and f.suffix.lower() in (_TEXT_SUFFIXES | _JSON_SUFFIXES)
        )
    else:
        raise ValueError(f"generic import: no such path: {root}")

    conversations: list[Conversation] = []
    for i, f in enumerate(files):
        conv = _parse_file(f, i)
        if conv is not None:
            conversations.append(conv)
    return conversations
