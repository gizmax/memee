"""ChatGPT ``conversations.json`` adapter.

The OpenAI data export ships a ``conversations.json``: a JSON array of
conversations, each with a ``mapping`` — a dict of nodes keyed by id, each
node carrying an optional ``message`` and a ``parent``/``children`` graph.
The linear thread has to be reconstructed from that tree. We take the
pragmatic route the miner cares about: collect every node that has a real
user/assistant message, order them by the message's ``create_time``, and
flatten. System and tool nodes are dropped; empty parts are dropped.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from memee.engine.import_history import Conversation, Turn

logger = logging.getLogger(__name__)

_KEEP_ROLES = {"user", "assistant"}


def _ts(value) -> datetime | None:
    """A ChatGPT ``create_time`` (epoch float) → aware datetime, or None."""
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        # OverflowError: an absurd/inf create_time. Degrade to None and keep the
        # conversation rather than discarding all of its content.
        return None


def _text_from_content(content) -> str:
    """Prose from a ChatGPT ``message.content`` block."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    out: list[str] = []
    for part in parts:
        if isinstance(part, str):
            if part.strip():
                out.append(part)
        elif isinstance(part, dict):
            # Multimodal parts: keep any text field, ignore images/audio.
            txt = part.get("text") or part.get("content")
            if isinstance(txt, str) and txt.strip():
                out.append(txt)
    return "\n".join(out)


def _parse_conversation(raw: dict, index: int) -> Conversation | None:
    """One conversation object → a ``Conversation``, or None if empty."""
    mapping = raw.get("mapping")
    if not isinstance(mapping, dict):
        return None

    turns: list[tuple[float, Turn]] = []
    for order, node in enumerate(mapping.values()):
        if not isinstance(node, dict):
            continue
        message = node.get("message")
        if not isinstance(message, dict):
            continue
        author = message.get("author")
        role = ""
        if isinstance(author, dict):
            role = str(author.get("role") or "")
        role = role.lower()
        if role not in _KEEP_ROLES:
            continue
        text = _text_from_content(message.get("content")).strip()
        if not text:
            continue
        ct = message.get("create_time")
        sort_key = float(ct) if isinstance(ct, (int, float)) else float(order)
        turns.append((sort_key, Turn(role=role, text=text, ts=_ts(ct))))

    if not turns:
        return None
    turns.sort(key=lambda x: x[0])

    conv_id = str(
        raw.get("conversation_id") or raw.get("id") or f"chatgpt-{index}"
    )
    title = str(raw.get("title") or "").strip()
    started = _ts(raw.get("create_time")) or turns[0][1].ts
    return Conversation(
        id=conv_id,
        title=title,
        started_at=started,
        turns=[t for _, t in turns],
    )


def _resolve_files(path: str) -> list[Path]:
    """Resolve the export path to the conversation JSON file(s) to read.

    Handles three shapes:
      * a single ``conversations.json`` (classic small export),
      * a directory holding ``conversations.json``,
      * a **sharded** export folder with ``conversations-000.json`` …
        ``conversations-NNN.json`` (large / enterprise exports have no single
        ``conversations.json`` — this is what tripped a real import).
    A single shard file passed directly is read on its own. Files named
    ``conversation_asset_file_names.json`` (asset manifest, not conversations)
    are never treated as conversation data.
    """
    p = Path(path)
    if p.is_file():
        return [p]
    if p.is_dir():
        single = p / "conversations.json"
        if single.exists():
            return [single]
        shards = sorted(
            f for f in p.glob("conversations-*.json")
            if f.name != "conversation_asset_file_names.json"
        )
        if shards:
            return shards
        # last resort: any conversations*.json except the asset manifest
        return sorted(
            f for f in p.glob("conversations*.json")
            if f.name != "conversation_asset_file_names.json"
        )
    return []


def load(path: str | None) -> list[Conversation]:
    """Load a ChatGPT export into conversations.

    ``path`` may be ``conversations.json``, a single ``conversations-NNN.json``
    shard, or the unzipped export folder (single file **or** sharded).
    """
    if not path:
        raise ValueError("chatgpt import needs a path to the export folder or conversations.json")

    files = _resolve_files(path)
    if not files:
        raise ValueError(
            f"chatgpt import: no conversations file at {path}. Point at the unzipped "
            "export folder, or its conversations.json / conversations-000.json. "
            "(conversation_asset_file_names.json is not the conversations file.)"
        )

    conversations: list[Conversation] = []
    idx = 0
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except (json.JSONDecodeError, ValueError, OSError) as exc:
            logger.warning("chatgpt import: cannot read %s (%s)", f, exc)
            continue
        # The export is a top-level array; some variants wrap it in a dict.
        if isinstance(data, dict):
            data = data.get("conversations") or data.get("items") or [data]
        if not isinstance(data, list):
            continue
        for raw in data:
            if not isinstance(raw, dict):
                continue
            try:
                conv = _parse_conversation(raw, idx)
            except Exception as exc:  # pragma: no cover — defensive per-conv
                logger.warning("chatgpt import: skipping malformed conversation %d (%s)", idx, exc)
                idx += 1
                continue
            if conv is not None:
                conversations.append(conv)
            idx += 1
    return conversations
