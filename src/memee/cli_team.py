"""``memee team``: share notes with colleagues. The engine is :mod:`memee.team`."""

from __future__ import annotations

from contextlib import contextmanager

import click


@contextmanager
def _session():
    from memee.storage.database import get_session, init_db
    from memee.team import TeamError

    session = get_session(init_db())
    try:
        yield session
    except TeamError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


def _find(session, ref: str):
    from memee.engine.citations import resolve

    memory = resolve(session, ref)
    if memory is None:
        raise click.ClickException(f"There is no note {ref}.")
    return memory


@click.group("team")
def team():
    """Share notes with your team.

    Your Memee stays on your computer. The team sees only what you share.
    """


@team.command()
@click.argument("url")
@click.argument("code")
@click.option("--insecure", is_flag=True, help="Allow http:// to another computer.")
def join(url, code, insecure):
    """Join a team with the address and code from its admin."""
    from memee import team as t

    with _session() as s:
        state = t.join(s, url, code, insecure)
        click.echo(f"You are in {state['org']} as {state['me']['name']} ({state['me']['role']}).")
        got = t.sync(s)
        click.echo(f"{got.get('new', 0)} team notes are on this computer now.\n"
                   "None of yours were shared. Share one with: memee team share ID")


def _show(body: dict) -> None:
    """Everything that would be sent."""
    click.echo(f"{body['title']}\n  {body['content']}")
    for key in ("chosen", "severity", "trigger", "consequence", "alternative", "project"):
        if body.get(key):
            click.echo(f"  {key}: {body[key]}")
    if body["tags"]:
        click.echo(f"  tags: {', '.join(body['tags'])}")
    click.echo()


def _share_all(s, notes, space) -> None:
    from memee import team as t

    for m in notes:
        r = t.share(s, m, space)
        click.echo(f"{m.id[:8]} " + (
            "is there already; you confirmed it" if r.get("existing") and not r.get("own")
            else "is there already" if r.get("existing")
            else "updated" if r.get("updated") else "shared"))


@team.command()
@click.argument("ids", nargs=-1, required=True)
@click.option("--space", default=None, help="Who sees it. Default: everyone in the team.")
@click.option("--yes", "-y", is_flag=True, help="Do not ask.")
def share(ids, space, yes):
    """Share notes, or send a new version of ones you shared before."""
    from memee import team as t

    with _session() as s:
        state = t._state()
        notes = [_find(s, i) for i in ids]
        where = {t.target(state, m, space) for m in notes}
        for m in notes:
            _show(t.payload(s, m))
        if not yes:
            click.confirm(f"Share this with {' and '.join(sorted(where))}?", abort=True)
        _share_all(s, notes, space)


@team.command()
@click.option("--quiet", is_flag=True)
def sync(quiet):
    """Fetch what changed. Runs by itself about every 10 minutes of work."""
    from memee import team as t

    with _session() as s:
        got = t.sync(s)
    if not quiet:
        click.echo(", ".join(f"{v} {k}" for k, v in got.items() if v) or "Nothing new.")


@team.command()
def status():
    """Your team, spaces, and what is shared."""
    from memee import team as t
    from memee.storage.models import Project

    with _session() as s:
        state = t._state()
        rows = t._linked(s).values()
        copies = [m for m in rows if t.is_copy(m) and m.deprecated_at is None]
        here = {x["id"] for x in state["spaces"]}
        mine = [m for m in rows if not t.is_copy(m) and t.link(m).get("space") in here]
        click.echo(f"{state['org']} at {state['url']}\n"
                   f"You: {state['me']['name']}, {state['me']['role']}\n"
                   f"Spaces: {', '.join(x['name'] for x in state['spaces'])}\n"
                   f"Notes from colleagues: {len(copies)}\nNotes you shared: {len(mine)}\n"
                   f"Last sync: {state.get('last_sync', 'never')}")
        for pid, rule in (state.get("auto") or {}).items():
            if s.get(Project, pid) is None:
                click.echo(f"Does not share by itself any more: {rule['name']} was merged or "
                           "removed. Set it again for the project you use now.")
            elif rule["space"] not in {x["name"] for x in state["spaces"]}:
                click.echo(f"Does not share by itself: {rule['name']}, you are not in "
                           f"{rule['space']}")
            else:
                click.echo(f"Shares by itself: {rule['name']} with {rule['space']}")
        for m in mine:
            if t.link(m).get("pending"):
                click.echo(f"Not on the server, share it again: {m.id[:8]} {m.title}")
                continue
            try:
                changed = t._sha(t.payload(s, m)) != t.link(m).get("sent")
            except t.TeamError:
                continue
            if changed:
                click.echo(f"Changed since you shared it: {m.id[:8]} {m.title}")
        if state.get("last_error"):
            click.echo(f"The last sync failed: {state['last_error']}")


@team.command()
@click.argument("project")
@click.option("--space", default="everyone", show_default=True)
@click.option("--existing", is_flag=True,
              help="Also what is recorded already. Shows it and asks.")
@click.option("--off", is_flag=True, help="Stop.")
def auto(project, space, existing, off):
    """Share PROJECT's decisions, warnings and lessons by themselves."""
    from memee import team as t
    from memee.storage.projects import find_project

    with _session() as s:
        p = find_project(s, project)
        if p is None:
            raise click.ClickException(f"There is no project {project}.")
        t.set_auto(s, p, None if off else space)
        if off:
            click.echo(f"{p.name} is not shared by itself any more. What was shared stays.")
            return
        click.echo(f"From now on, decisions, warnings and lessons recorded in {p.name} go to "
                   f"{space}.")
        if not existing:
            return
        good = []
        for m in t.project_notes(s, p.id):
            if t.link(m):
                continue
            try:
                _show(t.payload(s, m))
                good.append(m)
            except t.TeamError as exc:
                click.echo(f"{m.title}\n  stays here: {exc}\n")
        if good and click.confirm(f"Share these {len(good)} notes with {space} now?"):
            _share_all(s, good, space)


@team.command()
@click.argument("note")
@click.option("--reason", default="", help="Colleagues will see it.")
@click.option("--replaced-by", default="", help="The shared note that holds now.")
def retire(note, reason, replaced_by):
    """Tell the team that a shared note no longer holds."""
    from memee import team as t

    with _session() as s:
        new = t.link(_find(s, replaced_by)) if replaced_by else None
        if replaced_by and not new:
            raise click.ClickException("The newer note is not shared yet. Share it first.")
        t.note_action(s, _find(s, note), "retire", reason=reason,
                      replaced_by=new["id"] if new else None)
        t.sync(s)
        click.echo("Retired.")


@team.command()
@click.argument("note")
def confirm(note):
    """Say that a colleague's note is right."""
    from memee import team as t

    with _session() as s:
        t.note_action(s, _find(s, note), "confirm")
        t.sync(s)
        click.echo("Confirmed.")


@team.command()
@click.argument("note")
@click.confirmation_option(prompt="Remove its text from the server and all computers?")
def erase(note):
    """Remove a shared note's text everywhere. Your original stays."""
    from memee import team as t

    with _session() as s:
        r = t.note_action(s, _find(s, note), "erase")
        t.sync(s)
        click.echo("Erased on the server. Colleagues' copies go with their next sync.")
        if not r.get("scrubbed", True):
            click.echo("The server's file is in use; the old text leaves its disk in a while.")


@team.command()
@click.confirmation_option(prompt="Leave the team and remove its notes from this computer?")
def leave():
    """Leave the team. What you shared stays with it."""
    from memee import team as t

    with _session() as s:
        click.echo(f"You left. {t.leave(s)} team notes were removed; your own stay.")


@team.command()
@click.option("--days", default=30, show_default=True)
def report(days):
    """Which shared notes provably helped a colleague."""
    from memee import team as t

    with _session():
        r = t.call(t._state(), "GET", f"/v1/report?days={days}")
    click.echo(f"Last {r['days']} days: {r['shared']} notes shared, {r['live']} in use.\n"
               f"{r['helped_a_colleague']} notes provably helped a colleague, {r['uses']} times.")
    for n in r["top"]:
        click.echo(f"  {n['title']} ({n['author']}): {n['people']} people, {n['uses']} times")


@team.command()
def members():
    """Who is in the team."""
    from memee import team as t

    with _session():
        r = t.call(t._state(), "GET", "/v1/members")
    click.echo(f"{len(r['members'])} of {r['seats']} seats, {r['licence']} until {r['until']}")
    names = [m["name"] for m in r["members"]]
    for m in r["members"]:
        twin = f" (id {m['id']})" if names.count(m["name"]) > 1 else ""
        click.echo(f"  {m['name']}{twin}, {m['role']}: {', '.join(m['spaces'])}")
    for i in r.get("invites", []):
        click.echo(f"  {i['name']}, invited as {i['role']} until {i['expires_at'][:10]}")


@team.command()
@click.argument("name")
@click.option("--role", type=click.Choice(["admin", "member", "reader"]), default="member",
              show_default=True)
@click.option("--space", "spaces", multiple=True, help="Besides everyone. Can repeat.")
@click.option("--revoke", is_flag=True, help="Cancel an invitation nobody used yet.")
def invite(name, role, spaces, revoke):
    """Invite a colleague (admins). Send them the printed command privately."""
    from memee import team as t

    with _session():
        state = t._state()
        if revoke:
            t.call(state, "DELETE", f"/v1/invites/{t._quote(name)}")
            click.echo(f"The invitation for {name} does not work any more.")
            return
        r = t.call(state, "POST", "/v1/invites",
                   {"name": name, "role": role, "spaces": list(spaces)})
        click.echo(f"For {name}, works once, for 7 days:\n\n"
                   f"  pipx install memee\n  memee team join {state['url']} {r['code']}")


@team.command()
@click.argument("name")
@click.confirmation_option(prompt="End their access?")
def remove(name):
    """End a colleague's access (admins). What they shared stays."""
    from memee import team as t

    with _session():
        r = t.call(t._state(), "DELETE", f"/v1/members/{t._quote(name)}")
        click.echo(f"{r['name']} has no access any more.")


@team.command()
@click.argument("name")
@click.argument("new_role", type=click.Choice(["admin", "member", "reader"]))
def role(name, new_role):
    """Change a colleague's role (admins). A reader cannot share."""
    from memee import team as t

    with _session():
        t.call(t._state(), "PUT", f"/v1/members/{t._quote(name)}/role", {"role": new_role})
        click.echo(f"{name} is now {new_role}.")


@team.command()
@click.argument("name")
@click.option("--add", multiple=True, help="A member to add. Can repeat.")
@click.option("--drop", multiple=True, help="A member to take out. Can repeat.")
def space(name, add, drop):
    """Create a space, or change who is in it (admins).

    Only its members see a space's notes.
    """
    from memee import team as t

    with _session() as s:
        state = t._state()
        if not add and not drop:
            t.call(state, "POST", "/v1/spaces", {"name": name})
            click.echo(f"The space {name} is ready. You are in it.")
        for method, who in [("PUT", w) for w in add] + [("DELETE", w) for w in drop]:
            t.call(state, method, f"/v1/spaces/{t._quote(name)}/members/{t._quote(who)}")
            click.echo(f"{who} is {'in' if method == 'PUT' else 'out of'} {name}.")
        t.sync(s)
