# How Memee works

A map for users and contributors. All settings are environment variables with the
prefix `MEMEE_`; the full list with comments is in `src/memee/config.py`.

## The life of a note

1. **It is written** by an agent (MCP), by you (CLI), or found in a finished
   conversation. The quality gate checks the shape, looks for duplicates and rates it.
   A note found by a model waits in the *staging pen* (`memee stage list`).
2. **It is used.** Confidence starts at 0.5. Use in another project counts ×1.5, by
   another model family ×1.3. Showing a note is not a use; citing it is.
3. **It matures:** hypothesis → tested → validated → canon. The top steps need use
   over weeks in several projects, and canon needs your confirmation.
4. **It ends.** Notes nobody uses retire after 60 days (`MEMEE_ARCHIVE_UNUSED_DAYS`,
   0 = never). Decisions and notes you wrote yourself never expire by age.
   `memee restore --aged-out` brings retired notes back.

## Realms

*Professional* is shared across your work agents, *personal* is private by default,
*project* is what you are on now. `memee brain policy` shows the rules.

## What still holds

- `memee decide "B" --replaces <old>` or `memee supersede NEW OLD`: the old decision
  stays readable but leaves briefings.
- `memee currency --apply` compares each note with newer notes of its project using a
  model and attaches the correction. Nothing is hidden. Every finding is asked twice;
  in our check about three of four confirmed corrections were right, so read them as
  a hint with a link to the newer note.

## Briefings

`get_briefing` (MCP) and `memee brief --task` return critical warnings, open work and
the notes for the task, within `MEMEE_BRIEF_TOKEN_BUDGET` tokens (1,200). Per prompt, the
Claude Code hook adds a note only when the prompt has a topic and the note matches it.
With `MEMEE_BRIEF_PICK_BASE_URL` and `_MODEL` a model picks from the 25 best candidates.

## A model for the background work

Learning from conversations, currency checks and merging of rules need any
OpenAI-compatible endpoint:

```bash
export MEMEE_SESSION_LLM_BASE_URL=http://127.0.0.1:11434/v1
export MEMEE_SESSION_LLM_MODEL=<model name>
export MEMEE_SESSION_LLM_FALLBACK_BASE_URL=…   # optional second server
memee learn --drain --until-empty              # read waiting conversations now
memee dream                                    # the nightly pass
memee dream-schedule install                   # every night at 03:30
```

Without an endpoint these steps are skipped and the rest works. Folders listed in
`~/.memee/learn-exclude` are never learned from.

Notes in more than one language: `MEMEE_SEARCH_LANGUAGES="English, German"` adds a
short gloss, so a question in one language finds a note in the other.

## Measuring

| Command | Answers |
|---|---|
| `memee proof` | Which notes were provably used, where, and across which apps |
| `memee adoption --layers` | Shown against used, per part of the briefing |
| `memee eval brief` / `eval briefing` | Are the chosen notes relevant? Judged by a model; run it on a copy |

## Where things are

`src/memee/engine/` holds the logic (`router`, `search`, `quality_gate`, `confidence`,
`lifecycle`, `dream`, `currency`, `consolidate`, `supersede`, `session_llm`),
`src/memee/storage/` the database, `mcp_server.py` the tools, `gateway.py` the gateway,
`serve_http.py` and `oauth.py` the remote connector. SQLite is the default;
`MEMEE_DATABASE_URL` switches to Postgres, which is tested less.
