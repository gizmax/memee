"""``memee supersede``, ``memee gloss``, ``memee currency`` and
``memee proof``. Registered from ``cli.py``."""

from __future__ import annotations

import click


@click.command("supersede")
@click.argument("new", required=False)
@click.argument("old", required=False)
@click.option("--undo", "undo_id", default="", metavar="OLD",
              help="Put a replaced decision back into circulation.")
@click.option("--scan", "do_scan", is_flag=True,
              help="Ask the local LLM which decisions a newer one replaced (writes nothing).")
def supersede(new, old, undo_id, do_scan):
    """Mark decision OLD as replaced by NEW (ids or prefixes).

    OLD stays readable as history but leaves briefings and ranks last in
    search."""
    from memee.engine import supersede as engine
    from memee.engine.citations import resolve
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())

    def need(ref):
        m = resolve(session, ref)
        if m is None:
            raise click.ClickException(f"no single memory matches {ref!r}")
        return m

    try:
        if do_scan:
            from memee.engine.scope_label import live_endpoint

            ep = live_endpoint()
            if ep is None:
                raise click.ClickException("no session-LLM endpoint is reachable")
            rows = engine.scan(session, endpoint=ep, timeout=120)
            for r in rows:
                if r["replaced"]:
                    click.echo(f"{r['new']} replaces {r['old']}\n"
                               f"  old: {r['old_title']} — {r['old_says']}\n"
                               f"  new: {r['new_title']} — {r['new_says']}")
            click.echo(f"{sum(r['replaced'] for r in rows)} of {len(rows)} pairs; "
                       "confirm one with: memee supersede NEW OLD")
            return
        if undo_id:
            m = need(undo_id)
            if not engine.undo(session, m, actor="cli"):
                raise click.ClickException("that memory is not replaced by anything")
            session.commit()
            click.echo(f"Back in circulation: {m.title}")
            return
        if not new or not old:
            raise click.UsageError("give NEW and OLD, --undo OLD, or --scan")
        a, b = need(new), need(old)
        if not engine.mark(session, a, b, actor="cli"):
            raise click.ClickException("nothing to do: same memory, already replaced, or a circle")
        session.commit()
        click.echo(f"'{a.title}' replaces '{b.title}'")
    finally:
        session.close()


@click.command("gloss")
@click.option("--apply", "do_apply", is_flag=True, help="Write (default: dry run).")
@click.option("--limit", "-n", type=int, default=0, help="At most this many (0 = all).")
@click.option("--timeout", type=float, default=180.0, show_default=True)
def gloss(do_apply, limit, timeout):
    """Give each memory a short gloss in your other language, so a question in
    one finds a note in the other. Needs MEMEE_SEARCH_LANGUAGES, e.g.
    "Czech, English", and a session-LLM endpoint."""
    from memee.engine import gloss as engine
    from memee.engine.scope_label import live_endpoint
    from memee.storage.database import get_session, init_db

    if not engine.enabled():
        raise click.ClickException("set MEMEE_SEARCH_LANGUAGES to two or more languages")
    ep = live_endpoint()
    if ep is None:
        raise click.ClickException("no session-LLM endpoint is reachable")
    session = get_session(init_db())
    try:
        rep = engine.write_glosses(
            session, apply=do_apply, limit=limit, endpoint=ep, timeout=timeout,
            progress=lambda r: click.echo(f"  {r['written']}/{r['candidates']}", err=True),
        )
    finally:
        session.close()
    if not do_apply:
        for r in rep["rows"]:
            click.echo(f"{r['id']}  {r['title']}\n    {r['gloss']}")
    click.echo(f"{'wrote' if do_apply else 'would write'} {rep['written']} of "
               f"{rep['candidates']} ({rep['failed_batches']} failed batches)")


@click.command("currency")
@click.option("--apply", "do_apply", is_flag=True, help="Write (default: dry run).")
@click.option("--limit", "-n", type=int, default=0, help="At most this many (0 = all).")
@click.option("--timeout", type=float, default=120.0, show_default=True)
@click.option("--list", "do_list", is_flag=True, help="Show the corrections already attached.")
def currency(do_apply, limit, timeout, do_list):
    """Find notes that a newer note of the same project made (partly) untrue
    and attach the correction, so whoever reads the note sees what holds now.
    The note itself stays as it is. Needs a session-LLM endpoint."""
    from memee.engine import currency as engine
    from memee.engine.scope_label import live_endpoint
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())

    def show(r):
        click.echo(f"{r['id']}  {r['title']}\n    no longer: {r['said']}\n"
                   f"    since {r['since']}: {r['now']}  [mem:{r['by'][:8]}]")

    try:
        if do_list:
            for m in engine._notes(session):
                if mark := engine.outdated(m):
                    show({"id": m.id[:8], "title": m.title, **mark})
            return
        ep = live_endpoint()
        if ep is None:
            raise click.ClickException("no session-LLM endpoint is reachable")
        rep = engine.check(
            session, apply=do_apply, limit=limit, endpoint=ep, timeout=timeout,
            progress=lambda r: r["checked"] % 50 or click.echo(
                f"  {r['checked']}/{r['candidates']}, {r['outdated']} outdated", err=True))
    finally:
        session.close()
    for r in rep["rows"]:
        show(r)
    click.echo(f"{rep['outdated']} of {rep['checked']} notes outdated"
               f"{'' if do_apply else ' (dry run)'}, {rep['failed']} unanswered")


@click.command("proof")
@click.option("--days", type=float, default=30, show_default=True)
@click.option("--quiet-percent", type=int, default=0,
              help="Also compare the groups of MEMEE_BRIEF_QUIET_PERCENT.")
@click.option("--json", "as_json", is_flag=True)
def proof(days, quiet_percent, as_json):
    """What the memory provably did: notes used, by whom, across which apps.
    Counts citations and other evidence of use, never "was shown". The dream
    keeps one per month in ~/.memee/briefs/proof-YYYYMM.md."""
    import json
    from datetime import timedelta

    from memee.engine import proof as engine
    from memee.storage.database import get_session, init_db
    from memee.storage.models import utcnow

    session = get_session(init_db())
    try:
        rep = engine.report(session, since=utcnow() - timedelta(days=days))
        groups = None
        if quiet_percent:
            from memee.engine.quiet_eval import compare

            groups = compare(session, percent=quiet_percent, days=days)
    finally:
        session.close()
    click.echo(json.dumps({**rep, "groups": groups}, ensure_ascii=False, indent=1)
               if as_json else engine.render(rep, groups))
