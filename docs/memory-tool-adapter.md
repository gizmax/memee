# Memory Tool adapter — Memee behind Anthropic's `memory_20250818`

The [memory tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool)
is **client-side**: the API only asks for file operations under `/memories`,
and your application executes them against storage you control. Point that
storage at Memee and an agent written straight against the Messages API gets
the whole institutional memory — quality gate, confidence, dedup, provenance —
without ever knowing MCP exists.

```
/memories
├── canon/patterns/<slug>.<id8>.md      → Memory(type=pattern)
├── canon/lessons/<slug>.<id8>.md       → Memory(type=lesson)
├── canon/other/<slug>.<id8>.md         → Memory(type=observation)
├── decisions/<slug>.<id8>.md           → Memory + Decision
├── warnings/<severity>/<slug>.<id8>.md → Memory + AntiPattern
└── notes/…                             → free-form agent files on disk
```

Same layout as the CMAM bridge, so an agent that learned the tree in a managed
Claude container finds the same shape here.

## Wiring it to the SDK tool runner

```python
import anthropic
from anthropic.tools import BetaAbstractMemoryTool  # optional helper base

from memee.adapters import MemeeMemoryTool, TOOL_DEFINITION, is_error_result

memee = MemeeMemoryTool()          # or MemeeMemoryTool(db_url="sqlite:///…")
client = anthropic.Anthropic()

messages = [{"role": "user", "content": "Add rate limiting to the ingest API."}]

while True:
    message = client.messages.create(
        model="claude-opus-5",
        max_tokens=2048,
        messages=messages,
        tools=[TOOL_DEFINITION],   # {"type": "memory_20250818", "name": "memory"}
    )
    if message.stop_reason != "tool_use":
        print(message.content)
        break

    results = [
        {
            "type": "tool_result",
            "tool_use_id": block.id,
            "content": (out := memee.handle(block.input)),
            "is_error": is_error_result(out),
        }
        for block in message.content
        if block.type == "tool_use"
    ]
    messages += [
        {"role": "assistant", "content": message.content},
        {"role": "user", "content": results},
    ]
```

With the SDK helpers you skip the loop: subclass `BetaAbstractMemoryTool` (or
pass a handler to `betaMemoryTool` in TypeScript) and delegate each of the six
commands to `MemeeMemoryTool`, then hand it to
`client.beta.messages.tool_runner(...)` and call `.until_done()`.

## Beta headers

The memory tool itself **needs no beta header**. The header shows up only when
you pair it with context editing, which is the point of the pairing — Claude
writes what matters into Memee before old tool results are cleared:

```python
client.beta.messages.create(
    ...,
    tools=[TOOL_DEFINITION],
    betas=["context-management-2025-06-27"],
    context_management={"edits": [{"type": "clear_tool_uses_20250919"}]},
)
```

## What writes do

`create` under a knowledge directory runs the real Memee quality gate
(validate → dedup → source classify → quality score). A rejection comes back
as an `Error: …` string in the `tool_result`, not an exception — the model
reads the reason and rewrites the file. A near-duplicate is merged into the
existing memory and the tool says so. `delete` **deprecates**; it never
hard-deletes a row. Notes live on the filesystem
(`~/.memee/memory-tool-notes/`, overridable with `notes_root=`) and stay out of
the confidence pipeline entirely.

Front matter carries the structured fields: `tags:` for every type,
`trigger:`/`consequence:`/`alternative:` for `warnings/`, `chosen:`/`over:` for
`decisions/`. The generated header of an existing file is read-only; edits
apply to the body below it.
