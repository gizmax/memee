"""Claude Code JSONL-transcript adapter.

Claude Code already writes one JSONL file per session under
``~/.claude/projects/<slug>/<session>.jsonl``. The transcript miner
(``engine/transcript.py``) knows how to read those, so this adapter reuses
``parse_transcript`` verbatim and only adds discovery: with no path it walks
every project's transcripts; with a path it reads that file or directory.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

from memee.engine.import_history import Conversation, Turn
from memee.engine.transcript import parse_transcript, transcript_session_id

logger = logging.getLogger(__name__)


def _discover(path: str | None) -> list[Path]:
    """The JSONL files to import."""
    if path:
        p = Path(path).expanduser()
        if p.is_file():
            return [p]
        if p.is_dir():
            return sorted(p.rglob("*.jsonl"))
        return []
    root = Path.home() / ".claude" / "projects"
    if not root.exists():
        return []
    return sorted(root.glob("*/*.jsonl"))


def _mtime(p: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def _title_for(p: Path, turns: list[Turn]) -> str:
    """A readable title: project slug plus the opening user ask."""
    project = p.parent.name.replace("-", " ").strip()
    first_user = next(
        (t.text for t in turns if t.role == "user" and t.text.strip()), ""
    )
    opener = first_user.strip().splitlines()[0][:80] if first_user else ""
    if project and opener:
        return f"{project}: {opener}"
    return opener or project or p.stem


def load(path: str | None) -> list[Conversation]:
    """Load Claude Code transcripts into conversations."""
    conversations: list[Conversation] = []
    for jsonl in _discover(path):
        try:
            t_turns = parse_transcript(jsonl)
        except Exception as exc:  # pragma: no cover — parse_transcript is defensive
            logger.warning("claude-code import: skipping %s (%s)", jsonl, exc)
            continue
        if not t_turns:
            continue
        turns = [Turn(role=t.role, text=t.text, ts=None) for t in t_turns]
        conv_id = transcript_session_id(jsonl) or jsonl.stem
        conversations.append(Conversation(
            id=str(conv_id),
            title=_title_for(jsonl, turns),
            started_at=_mtime(jsonl),
            turns=turns,
        ))
    return conversations
