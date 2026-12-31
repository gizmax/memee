"""Forgiving arguments for the MCP tools.

Many clients call a tool from memory of its name, before they have seen its
schema. FastMCP drops an argument it does not know without a word, so
``project="Orbita"`` or ``rationale="…"`` vanished and the decision was stored
without its project or its reason (30 days of one brain: 94 calls lost the
project, 37 the reason, 17 failed for a missing ``chosen``).

:func:`normalize` renames what is clearly the same thing under another name,
fills a missing title from the text, and returns the names it could not place,
which the server then reports back to the caller.
"""

from __future__ import annotations

import json

_PROJECT = {"project": "project_path", "project_name": "project_path"}
#: tool -> {name an agent uses: the tool's own name}; first match wins.
ALIASES: dict[str, dict[str, str]] = {
    "decision_record": {
        **_PROJECT, "decision": "chosen", "choice": "chosen", "content": "rationale",
        "reasoning": "rationale", "reason": "rationale", "why": "rationale",
        "context": "rationale", "topic": "title", "name": "title",
        "supersedes": "replaces",
    },
    "memory_record": {**_PROJECT, "body": "content", "text": "content", "kind": "type"},
    "antipattern_record": {
        **_PROJECT, "description": "consequence", "content": "consequence",
        "when": "trigger", "name": "title",
    },
    "get_briefing": {**_PROJECT, "query": "task", "topic": "task"},
    "memory_search": {**_PROJECT, "q": "query", "task": "query"},
    "context_write": {"body": "content", "project_path": "project"},
}


def _headline(text: str) -> str:
    line = " ".join(str(text or "").split())
    if len(line) <= 90:
        return line
    return line[:90].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"


def normalize(tool: str, arguments: dict, properties: dict) -> tuple[dict, list[str]]:
    """``(arguments, names not understood)``. ``properties`` is the tool's own
    JSON schema ``properties``; a value already given is never overwritten."""
    args = {k: v for k, v in (arguments or {}).items() if k in properties}
    unknown = []
    for name, value in (arguments or {}).items():
        if name in properties:
            continue
        real = ALIASES.get(tool, {}).get(name)
        if real not in properties:
            unknown.append(name)
        elif not args.get(real):
            args[real] = value
        elif args[real] != value:
            unknown.append(name)
    for name, value in args.items():
        # A list where the tool takes text: "a,b" for tags, JSON otherwise.
        if properties[name].get("type") == "string" and isinstance(value, (list, dict)):
            flat = name == "tags" and isinstance(value, list)
            args[name] = (
                ",".join(map(str, value)) if flat else json.dumps(value, ensure_ascii=False)
            )
    if tool == "decision_record":
        if not args.get("chosen"):
            args["chosen"] = args.get("rationale") or args.get("title") or ""
            if args["chosen"] == args.get("rationale"):
                args.pop("rationale", None)
        if not args.get("title"):
            args["title"] = _headline(args["chosen"])
    elif tool == "memory_record":
        args.setdefault("type", "observation")
        if not args.get("title"):
            args["title"] = _headline(args.get("content"))
    elif tool == "antipattern_record":
        lead = args.get("title") or args.get("trigger") or args.get("consequence")
        for name in ("title", "trigger", "consequence"):
            if not args.get(name):
                args[name] = _headline(lead) if name == "title" else (lead or "")
    return args, unknown
