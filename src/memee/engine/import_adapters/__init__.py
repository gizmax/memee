"""Import adapters — one per source, all producing ``list[Conversation]``.

Each adapter is a plain callable ``load(path) -> list[Conversation]``. It is
tolerant by contract: a corrupt file, a message with no text, an unexpected
shape — all are skipped and logged, never raised. A backlog import that dies
on the one malformed conversation in a thousand is useless.

``get_adapter(source)`` maps a CLI source name to its loader.
"""

from __future__ import annotations

from typing import Callable

from memee.engine.import_history import Conversation


def get_adapter(source: str) -> Callable[[str | None], list[Conversation]]:
    """Return the loader for ``source`` (raises ``ValueError`` if unknown)."""
    key = (source or "").strip().lower()
    if key == "chatgpt":
        from memee.engine.import_adapters.chatgpt import load
        return load
    if key == "claude":
        from memee.engine.import_adapters.claude import load
        return load
    if key in ("claude-code", "claude_code", "claudecode"):
        from memee.engine.import_adapters.claude_code import load
        return load
    if key in ("claude-ai", "claude_ai", "claudeai"):
        # Inbox puller: the conversations it fetched, in the export shape.
        from memee.engine.import_adapters.claude_ai import load
        return load
    if key in ("generic", "json"):
        from memee.engine.import_adapters.generic import load
        return load
    raise ValueError(
        f"unknown import source {source!r}; "
        "expected one of: chatgpt, claude, claude-ai, claude-code, generic, json"
    )
