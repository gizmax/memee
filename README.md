# Memee

[![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![python](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![pypi](https://img.shields.io/pypi/v/memee)](https://pypi.org/project/memee/)

**One memory for every AI you use. It lives on your machine, and it knows what still holds.**

You explain a decision to Claude on Monday. On Tuesday Codex asks again, and the
local model has never heard of it. Memee keeps decisions, mistakes and facts in
one place and hands the right few to whichever AI you open next. When a newer
note changes an older one, it says so.

```bash
pipx install memee          # or: pipx install "memee[vectors]"  (search by meaning)
memee setup                 # finds your AI apps and connects them
```

Free, MIT, no account. Your memory is one SQLite file: `~/.memee/memee.db`.

## What it does

**Shares one memory.** Claude Code, Claude Desktop, Codex, Cursor, Gemini CLI and
other MCP clients read and write the same store. Models that cannot use tools get
it through a local gateway. The Claude and ChatGPT apps, also on a phone, get it
through a private connector.

**Says what no longer holds.** A decision can replace another one; the old one
stays readable but leaves the briefings. With a local model configured, Memee also
compares notes with newer ones and shows the correction next to the old text:
"a newer note (12 Dec) says: 12 countries, not 24".

**Briefs instead of dumping.** At the start of a task the agent gets the few notes
that fit it, within 1,200 tokens. A prompt with no topic ("ok, go on") gets nothing.

**Learns from your conversations.** Finished Claude Code, Codex and gateway sessions
are read by a model you choose, on your own machine if you like. What it finds waits
in a pen until it is approved or passes the checks.

**Shows whether it helped.** `memee proof` counts notes that were really used, with
the conversation where it happened. "Was shown" does not count.

## First minutes

```bash
memee pack install python-web       # optional: 61 ready-made notes
memee decide "SQLite" --over "Postgres" --reason "one user, no server to run"
memee record pattern "Retry with jitter" --tags http,reliability \
  -c "Exponential backoff capped at 30 s, because synchronized retries overload the server."
memee search "database"
memee brief --task "add retries to the API client"
memee doctor                        # checks the setup, changes nothing
```

After `memee setup`, Claude Code gets its briefings through hooks on its own. Other
clients get a short instruction to ask for them. `memee setup --no-hooks` skips the
hooks, `--dry-run` shows what would change.

### Search by meaning

The plain install searches by words. To find a note that says the same thing in
other words, add the `vectors` extra. It brings PyTorch and, on first use, downloads
the Qwen3-Embedding-0.6B model (about 1.2 GB). Everything runs locally.

```bash
pipx install --force "memee[vectors]"
memee embed                         # index what you already have
```

## Local models: `memee gateway`

An OpenAI-compatible address in front of Ollama, LM Studio, vLLM, oMLX or any
similar server. The chat app needs no plugin; it only gets a different base URL.

```bash
memee gateway add ollama http://127.0.0.1:11434/v1
memee gateway run                   # http://127.0.0.1:7880/v1
memee gateway key                   # the key to paste into the chat app
```

Each question reaches the model with who you are and the notes that match it. If
memory has nothing on a topic, the model is told so instead of being left to guess.
`http://127.0.0.1:7880/p/<Project>/v1` keeps it to one project. Needs
`pip install "memee[api,vectors]"`.

## On your phone: `memee connector`

On macOS with [Tailscale](https://tailscale.com):

```bash
memee connector up                  # prints an https address and an owner code
```

Add the address in the Claude or ChatGPT app as a custom connector and confirm with
the owner code. The address is reachable from the internet, so access is guarded by
OAuth 2.1: without the owner code nobody gets in. Your Mac has to be running.
Details: [docs/remote-serve.md](docs/remote-serve.md).

## Bring your history

```bash
memee import chatgpt ~/Downloads/chatgpt-export/            # preview, writes nothing
memee import chatgpt ~/Downloads/chatgpt-export/ --cluster --commit
memee stage list                                            # look at what came in
memee stage commit --all
```

Works with ChatGPT and Claude exports, Claude Code transcripts and a folder of
notes. An import can be taken back whole. See
[docs/import-history.md](docs/import-history.md).

## Your data

- Everything is stored in `~/.memee` on your machine. Memee sends no telemetry.
- Text leaves the machine only when you point Memee at a remote model, use the
  connector, or an AI app you connected reads a note and sends it to its own model.
- Private notes (the *personal* realm) are kept out of shared reads by default.
- Passwords, API keys and identity documents are refused or redacted on the way in.
- `memee forget <id> --purge` really deletes. `memee export --format md` takes
  everything with you.

## What we can and cannot prove

The test suite has over 3,000 tests and you can run it. `memee benchmark` runs our
own simulation of seven memory tasks: 81.1 of 88 points. It is our scenario and
our scoring, so read it as a regression test, not as a ranking of products.

We do not claim that Memee saves you a given number of hours. In our own daily use
most notes that are shown are not visibly used, and raising that share is what we
work on. `memee proof` gives you the number for your setup. Methods and older
simulations: [docs/benchmarks.md](docs/benchmarks.md).

## How it works

| Part | Job |
|---|---|
| Quality gate | Checks, deduplicates and rates a note before it is stored |
| Confidence | Rises with use in other projects and by other models, falls when a note fails |
| Router | Picks the notes for a task and keeps to the token limit |
| Currency | Finds notes that a newer note made untrue (needs a local model) |
| Dream | Nightly: links related notes, merges variants of one rule, retires what nobody uses |
| Decisions | Never expire by age. Only a newer decision or you can retire them |

More, with the settings: [docs/how-it-works.md](docs/how-it-works.md).

An MCP server with 21 tools (30 with `MEMEE_MCP_ADMIN=1`) comes with the install.
For a client that `memee setup` does not know:

```json
{ "mcpServers": { "memee": { "command": "memee", "args": ["serve"] } } }
```

## Upgrading from 2.x

```bash
cp ~/.memee/memee.db ~/.memee/memee.db.bak
pipx upgrade memee
memee doctor --fix-hooks            # new, faster hook for Claude Code
memee embed --rebuild               # only if you use vectors
```

The database is upgraded on first use. The embedding model changed, so vectors made
by 2.4 have to be rebuilt once. See the [changelog](CHANGELOG.md).

## Teams

Everyone keeps their own Memee, and only the notes you share reach the team:

```bash
memee team join https://team.example.com CODE
memee team share 52e31ff3
```

Colleagues' notes come as copies, marked with their author, and work offline. This part is
free. The team's server is a separate paid package you run yourself, still in preparation;
write to [info@memee.eu](mailto:info@memee.eu) to try it early. More in
[docs/editions.md](docs/editions.md).

## Contributing

```bash
pip install -e ".[dev]"
pytest tests/ -q && ruff check .
```

Before a large pull request, open a short issue about the direction. More in
[CONTRIBUTING.md](CONTRIBUTING.md).

[MIT licence](LICENSE)
