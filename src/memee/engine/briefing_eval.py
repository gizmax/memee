"""Is a task briefing useful? ``memee eval briefing``.

Replays the tasks agents really asked a briefing for (Claude Code transcripts)
with each way of choosing notes (``brief_pick``), read-only, and lets a local
model score every shown note: 2 would change the work, 1 same area, 0 off
topic. Compare rows within one run; the absolute numbers are the judge's.
"""

from __future__ import annotations

import json
import random
import re
import time
from pathlib import Path

JUDGE_SYSTEM = (
    "You judge notes offered to an AI agent at the start of a task. Score each "
    "note: 2 = knowing it would change what the agent does in this task or "
    "prevent a mistake; 1 = same area but would not change anything; 0 = "
    "irrelevant. Be strict. Answer JSON only: {\"<note number>\": score, ...}"
)
_BATCH = 13


def collect_tasks(root=None, *, days: float = 14) -> list[dict]:
    """``{task, project}`` of every distinct ``get_briefing`` call."""
    root = Path(root) if root else Path.home() / ".claude" / "projects"
    since, tasks = time.time() - days * 86400, {}
    for path in sorted(root.glob("*/*.jsonl")):
        try:
            if path.stat().st_mtime < since:
                continue
            with path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "get_briefing" not in line or '"tool_use"' not in line:
                        continue
                    _from_line(line, tasks)
        except OSError:
            continue
    return list(tasks.values())


def _from_line(line: str, tasks: dict) -> None:
    try:
        row = json.loads(line)
        content = row["message"]["content"]
    except (ValueError, KeyError, TypeError):
        return
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        args = block.get("input")
        if not str(block.get("name", "")).endswith("get_briefing") or not isinstance(args, dict):
            continue
        task = str(args.get("task") or "").strip()
        if task:
            project = args.get("project_path") or args.get("project") or row.get("cwd") or ""
            tasks[task] = {"task": task, "project": str(project)}


def replay(engine, tasks: list[dict], modes: list[str], *, sample: int, seed: int) -> list[dict]:
    """``{task, project, shown: {mode: [memory id]}, notes: {id: text}}``."""
    from memee.engine.brief_eval import read_only_session
    from memee.engine.citations import resolve
    from memee.engine.router import smart_briefing
    from memee.storage.projects import find_project

    tasks = sorted(tasks, key=lambda t: t["task"])
    random.Random(seed).shuffle(tasks)
    rows = []
    with read_only_session(engine) as session:
        for t in tasks:
            if len(rows) >= sample:
                break
            project = find_project(session, t["project"]) if t["project"] else None
            if project is None:
                continue
            row = {"task": t["task"], "project": project.name, "shown": {}, "notes": {}}
            for mode in modes:
                text = smart_briefing(session, project.path, task=t["task"], select=mode)
                ids = []
                for ref in dict.fromkeys(re.findall(r"\[mem:([0-9a-f]{8})", text)):
                    m = resolve(session, ref)
                    if m is not None:
                        ids.append(m.id)
                        row["notes"][m.id] = f"[{m.type}] {m.title}\n{(m.content or '')[:600]}"
                row["shown"][mode] = ids
            rows.append(row)
    return rows


def judge(rows: list[dict], endpoint, *, workers: int = 2) -> list[str]:
    """Adds ``scores: {memory id: 0|1|2}`` and returns what went wrong; an
    unanswered note has no score."""
    from concurrent.futures import ThreadPoolExecutor

    from memee.engine.session_llm import call_llm

    errors: list[str] = []

    def ask(job):
        row, ids = job
        notes = "\n\n".join(f"NOTE {i}: {row['notes'][m]}" for i, m in enumerate(ids))
        try:
            reply = call_llm(
                [{"role": "system", "content": JUDGE_SYSTEM},
                 {"role": "user", "content":
                     f"PROJECT: {row['project']}\nTASK: {row['task'][:900]}\n\n{notes}"}],
                endpoint=endpoint, think=False,
            )
            got = json.loads(re.search(r"\{.*\}", reply, re.S).group(0))
        except Exception as exc:
            errors.append(str(exc) or type(exc).__name__)
            got = {}
        return {m: got[str(i)] for i, m in enumerate(ids) if got.get(str(i)) in (0, 1, 2)}

    jobs = []
    for row in rows:
        row["scores"] = {}
        # Shuffled, so the judge cannot tell which way chose a note.
        ids = sorted(row["notes"])
        random.Random(1).shuffle(ids)
        jobs += [(row, ids[i:i + _BATCH]) for i in range(0, len(ids), _BATCH)]
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for (row, _), scores in zip(jobs, pool.map(ask, jobs)):
            row["scores"].update(scores)
    return errors


def report(rows: list[dict], modes: list[str]) -> dict[str, dict]:
    out = {}
    for mode in modes:
        scores = [row["scores"].get(i) for row in rows for i in row["shown"][mode]]
        judged = [s for s in scores if s is not None]
        n = len(rows) or 1
        out[mode] = {
            "tasks": len(rows),
            "shown": len(scores) / n,
            "useful": judged.count(2) / n,
            "off_topic": judged.count(0) / (len(judged) or 1),
            "helped": sum(
                any(row["scores"].get(i) == 2 for i in row["shown"][mode]) for row in rows),
            "unjudged": len(scores) - len(judged),
        }
    return out
