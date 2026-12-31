"""Did conversations left alone after their first prompt do any worse?

``MEMEE_BRIEF_QUIET_PERCENT`` puts a fixed share of conversations in a quiet
group (``brief_trim.is_quiet_session``: a hash of the conversation id, so both
groups can be recovered from the transcripts). This reads the transcripts and
compares what can be counted: how often the agent asked memory itself, how
often it used an older note, how often the user had to correct it.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from sqlalchemy.orm import Session

from memee.engine.brief_trim import is_quiet_session

_ASKED = re.compile(r'"name":\s*"[^"]*(?:get_briefing|memory_search|memory_get)"')
#: Fewer prompts than this and the groups got the same thing.
MIN_PROMPTS = 3


def compare(session: Session, *, percent: int, days: float = 14, root=None) -> dict:
    from memee.engine import transcript as t
    from memee.engine.citations import resolve

    root = Path(root) if root else Path.home() / ".claude" / "projects"
    since = time.time() - days * 86400
    groups = {
        name: {"conversations": 0, "prompts": 0, "asked": 0, "used": 0, "corrections": 0}
        for name in ("lines", "quiet")
    }
    for path in root.glob("*/*.jsonl"):
        try:
            if path.stat().st_mtime < since:
                continue
            turns = t.parse_transcript(path)
        except OSError:
            continue
        prompts = sum(x.role == "user" for x in turns)
        if prompts < MIN_PROMPTS:
            continue
        sid = t.transcript_session_id(path) or path.stem
        g = groups["quiet" if is_quiet_session(sid, percent) else "lines"]
        g["conversations"] += 1
        g["prompts"] += prompts
        with path.open(encoding="utf-8", errors="replace") as fh:
            g["asked"] += any("emee" in ln and _ASKED.search(ln) for ln in fh)
        own, used = t.recorded_here(path), set()
        for turn in turns:
            if turn.role != "assistant":
                continue
            for ref in t._CITE_RE.findall(turn.text or ""):
                m = resolve(session, ref.lower())
                if m is not None and m.id not in own and not t._is_echo(m, turn.timestamp):
                    used.add(m.id)
        g["used"] += len(used)
        g["corrections"] += sum(
            c.heuristic == "correction" for c in t.extract_candidates(turns)
        )
    return groups
