# Import your history

`memee import` reads what you already told other AIs and keeps what matters.

| Source | How to get it | Command |
|---|---|---|
| ChatGPT | Settings → Data controls → Export data, unzip | `memee import chatgpt <folder>` |
| Claude | Settings → Privacy → Export data, unzip | `memee import claude <folder>` |
| Claude Code | already on your disk | `memee import claude-code` |
| Notes | a folder of `.md`, `.txt` or `.json` | `memee import generic <folder>` |

Point it at the whole folder. A ChatGPT export may be one `conversations.json` or
several `conversations-*.json`; both work.

## Steps

```bash
memee import chatgpt ~/chatgpt-export --cluster            # preview, writes nothing
memee import chatgpt ~/chatgpt-export --cluster --commit   # into the staging pen
memee stage list
memee stage commit --all                                   # now your agents see it
memee dream                                                # link and deduplicate
memee forget --source import:chatgpt --purge               # take the import back
```

## What counts as important

- **Structure.** A Claude export names your projects and carries its own memory of
  you. Memee takes both directly.
- **Repetition.** With `--cluster`, conversations are grouped by meaning. A large
  group is a real topic; a single conversation is noise. This works for a lawyer's
  cases as well as for a developer's projects. Needs the `vectors` extra.
- **A model's judgement.** `--llm --judge` lets a local model name the topics and
  drop the incoherent ones. Set `MEMEE_LLM_BASE_URL` and `MEMEE_LLM_MODEL`.

If Memee already knows at least three of your projects, a ChatGPT import keeps only
conversations about them (`--no-match-known` turns this off).

You get one note per topic, a few facts for your profile, and the projects. Private
topics go to the *personal* realm.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--commit` | off | write to the pen instead of only counting |
| `--active` | off | skip the pen |
| `--cluster` | off | group by meaning |
| `--group-by auto\|project\|cluster` | auto | how topics are formed |
| `--llm`, `--judge` | off | a model writes the summary and judges the topics |
| `--min-project N` | 3 | how often a name must recur to be a project |
| `--keep-noise` | off | keep one-off conversations, short-lived |
| `--granular` | off | one timeline entry per conversation |

## Limits

- Without `--cluster` and without a model, only names that recur are recognised.
- The word rules are tuned for English and Czech. Other languages rely on `--cluster`.
- Identity documents and credentials are never stored; e-mails and phone numbers mark
  a note as confidential.
- Importing twice does not duplicate.
