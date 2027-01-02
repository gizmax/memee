# Memee and Memee Team

| | Memee | Memee Team |
|---|---|---|
| For | one person | a team that shares part of its notes |
| Package | `memee` (MIT) | `memee` for everyone, `memee-team` on one server |
| Where notes are | on your computer | on everyone's computer; shared ones also on your team's server |
| Personal notes | yes, private | yes, private; they cannot be shared |

Memee works alone and complete. A team adds a server that holds only what people share.

## Why the notes are not in one shared database

An earlier design (memee-team 0.1) kept everyone's notes in one database and filtered them by
owner. Only search used the filter, so other ways to read a note returned colleagues' private
ones. With a server that never receives a private note there is nothing to filter and
nothing to leak.

## Joining

An admin sends you one line:

```bash
pipx install memee && memee team join https://team.example.com CODE
```

Joining shares nothing. It offers to connect the AI apps on this computer. `memee team share ID` shows a note's text, asks, and sends it.
`memee team auto PROJECT` shares that project's new decisions, warnings and lessons by
themselves, until you turn it off with `--off`.

Colleagues' notes are marked "from Jana, team" wherever your AI sees them. You cannot
change them; you can confirm them, or hide one here with `memee forget ID`. Where one says
the opposite of yours, both stay and each shows who says otherwise.

`memee team leave` removes them from your computer. Your own notes stay.

## Turning personal notes off

`MEMEE_EDITION=pro` on a computer makes Memee refuse personal notes there. A team does not
need it: the server refuses them for everyone.
