"""Claude data-export adapter.

Claude's "Export data" ships a JSON array of conversations. The shape has
drifted across versions, so this parser is deliberately tolerant: each
conversation is a dict with a name/title, a created-at, and a list of
messages under one of several keys (``chat_messages``, ``messages``); each
message has a sender/role, a text (either a ``text`` field or a list of
content blocks) and a timestamp. When a key isn't where we expect it we
look for the first plausible one rather than give up.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from memee.engine.import_history import Conversation, Turn

logger = logging.getLogger(__name__)

_MESSAGE_KEYS = ("chat_messages", "messages", "conversation", "turns")
_ROLE_KEYS = ("sender", "role", "author", "from")
_TEXT_KEYS = ("text", "content", "message", "body")
_TS_KEYS = ("created_at", "create_time", "timestamp", "time", "updated_at")


def _norm_role(value) -> str:
    """Map a source sender label to ``user`` / ``assistant`` (or "")."""
    if isinstance(value, dict):
        value = value.get("role") or value.get("name") or ""
    v = str(value or "").strip().lower()
    if v in ("user", "human", "me"):
        return "user"
    if v in ("assistant", "ai", "claude", "bot", "model"):
        return "assistant"
    return ""


def _ts(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            # OverflowError: an absurd/inf timestamp. Degrade to None and keep
            # the conversation — a bad timestamp must not discard its content.
            return None
    s = str(value).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _text_from(message: dict) -> str:
    """Prose from a message: a plain text field or a list of content blocks."""
    for key in _TEXT_KEYS:
        val = message.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, list):
            out: list[str] = []
            for block in val:
                if isinstance(block, str) and block.strip():
                    out.append(block)
                elif isinstance(block, dict):
                    txt = block.get("text") or block.get("content")
                    if isinstance(txt, str) and txt.strip():
                        out.append(txt)
            if out:
                return "\n".join(out)
    return ""


def _find_messages(raw: dict) -> list:
    for key in _MESSAGE_KEYS:
        val = raw.get(key)
        if isinstance(val, list) and val:
            return val
    return []


def _first_present(d: dict, keys) -> object:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return None


def _parse_conversation(raw: dict, index: int) -> Conversation | None:
    conv_id = str(
        raw.get("uuid") or raw.get("id") or raw.get("conversation_id")
        or f"claude-{index}"
    )
    title = str(raw.get("name") or raw.get("title") or "").strip()
    started = _ts(_first_present(raw, _TS_KEYS))

    # A modern Claude export pre-summarises each conversation. That summary is
    # dense, already-distilled prose — far better mining fodder than the raw
    # (and often huge) ``chat_messages``. Prefer it: one assistant turn holding
    # the summary. Fall back to the message thread when there is no summary.
    summary = raw.get("summary")
    if isinstance(summary, str) and summary.strip():
        turn = Turn(role="assistant", text=summary.strip(), ts=started)
        return Conversation(id=conv_id, title=title, started_at=started, turns=[turn])

    messages = _find_messages(raw)
    if not messages:
        return None
    turns: list[Turn] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = _norm_role(_first_present(msg, _ROLE_KEYS))
        if not role:
            continue
        text = _text_from(msg).strip()
        if not text:
            continue
        turns.append(Turn(role=role, text=text, ts=_ts(_first_present(msg, _TS_KEYS))))
    if not turns:
        return None

    started = started or turns[0].ts
    return Conversation(id=conv_id, title=title, started_at=started, turns=turns)


def load(path: str | None) -> list[Conversation]:
    """Load a Claude export JSON into conversations.

    ``path`` may be the exported ``conversations.json`` or the folder holding
    it.
    """
    from pathlib import Path

    if not path:
        raise ValueError("claude import needs a path to the exported JSON")
    p = Path(path)
    if p.is_dir():
        cand = p / "conversations.json"
        p = cand if cand.exists() else p
    if p.is_dir() or not p.exists():
        raise ValueError(f"claude import: no such file: {p}")

    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        logger.warning("claude import: cannot read %s (%s)", p, exc)
        return []

    if isinstance(data, dict):
        data = data.get("conversations") or data.get("items") or [data]
    if not isinstance(data, list):
        return []

    conversations: list[Conversation] = []
    for i, raw in enumerate(data):
        if not isinstance(raw, dict):
            continue
        try:
            conv = _parse_conversation(raw, i)
        except Exception as exc:  # pragma: no cover — defensive per-conv
            logger.warning("claude import: skipping malformed conversation %d (%s)", i, exc)
            continue
        if conv is not None:
            conversations.append(conv)
    return conversations


# ── Full-export extras: explicit projects + curated memory blobs ───────────
#
# A Claude *data export* is a folder, not just a conversations file. Alongside
# ``conversations.json`` it ships ``projects/*.json`` (one real Claude Project
# each, with a name / description / prompt_template) and ``memories.json`` (a
# curated, model-written portrait of the user and per-project memory). These
# are pure signal — projects are *explicit* here, no frequency detection
# needed — so the import reads them directly. Both helpers are tolerant: a
# missing or malformed file yields an empty list, never an exception.


def load_projects(path: str | None) -> list[tuple[str, str, str]]:
    """Explicit Claude Projects from ``<export>/projects/*.json``.

    Returns ``[(name, description, prompt_template), …]``. Empty if the folder
    has no ``projects/`` directory.
    """
    from pathlib import Path

    if not path:
        return []
    proj_dir = Path(path) / "projects"
    if not proj_dir.is_dir():
        return []

    out: list[tuple[str, str, str]] = []
    for f in sorted(proj_dir.glob("*.json")):
        try:
            obj = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except (json.JSONDecodeError, ValueError, OSError) as exc:
            logger.warning("claude import: cannot read project %s (%s)", f, exc)
            continue
        if isinstance(obj, list):
            obj = obj[0] if obj else {}
        if not isinstance(obj, dict):
            continue
        name = str(obj.get("name") or "").strip()
        if not name:
            continue
        descr = str(obj.get("description") or "").strip()
        prompt = str(obj.get("prompt_template") or "").strip()
        out.append((name, descr, prompt))
    return out


def load_memory_blobs(path: str | None) -> list[tuple[str, str]]:
    """Curated memory blobs from ``<export>/memories.json``.

    Returns ``[(project_name, text), …]``: the account-wide
    ``conversations_memory`` (project_name ``""``) followed by each entry of
    the per-project ``project_memories`` dict, its key matched back to a
    project name via ``projects/``. Empty if there is no ``memories.json``.
    """
    from pathlib import Path

    if not path:
        return []
    mem_file = Path(path) / "memories.json"
    if not mem_file.exists():
        return []

    try:
        data = json.loads(mem_file.read_text(encoding="utf-8", errors="replace"))
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        logger.warning("claude import: cannot read memories.json (%s)", exc)
        return []

    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        return []

    # uuid → project name, to label per-project memories.
    uuid_to_name: dict[str, str] = {}
    proj_dir = Path(path) / "projects"
    if proj_dir.is_dir():
        for f in proj_dir.glob("*.json"):
            try:
                obj = json.loads(f.read_text(encoding="utf-8", errors="replace"))
            except (json.JSONDecodeError, ValueError, OSError):
                continue
            if isinstance(obj, list):
                obj = obj[0] if obj else {}
            if isinstance(obj, dict):
                uid = str(obj.get("uuid") or "").strip()
                nm = str(obj.get("name") or "").strip()
                if uid and nm:
                    uuid_to_name[uid] = nm

    out: list[tuple[str, str]] = []
    cm = data.get("conversations_memory")
    if isinstance(cm, str) and cm.strip():
        out.append(("", cm.strip()))

    pm = data.get("project_memories")
    if isinstance(pm, dict):
        for uid, text in pm.items():
            if isinstance(text, str) and text.strip():
                out.append((uuid_to_name.get(str(uid), ""), text.strip()))
    return out
