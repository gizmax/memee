"""``memee scope`` — where a memory applies (one project, or everywhere).

Registered from ``cli.py``; the engine is :mod:`memee.engine.scope_label`.
"""

from __future__ import annotations

import json

import click


@click.group("scope")
def scope_group():
    """Project-scoped vs general memories."""


@scope_group.command("label")
@click.option("--apply", "do_apply", is_flag=True,
              help="Write the labels (default: dry run, nothing written).")
@click.option("--limit", "-n", type=int, default=0, show_default=True,
              help="Label at most this many memories (0 = all unlabelled).")
@click.option("--batch", "batch_size", type=int, default=8, show_default=True,
              help="Memories per LLM call.")
@click.option("--timeout", type=float, default=180.0, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Print the full report as JSON.")
def scope_label_cmd(do_apply, limit, batch_size, timeout, as_json):
    """Ask the local LLM whether each unlabelled memory is one project's
    detail or general knowledge, and store the answer where session-learning
    stores it for new memories. Uses the session-LLM endpoint
    (MEMEE_SESSION_LLM_*); a down endpoint writes nothing."""
    from memee.engine import scope_label
    from memee.storage.database import get_session, init_db

    endpoint = scope_label.live_endpoint()
    if endpoint is None:
        raise click.ClickException("no session-LLM endpoint is reachable")
    session = get_session(init_db())

    def progress(rep):
        if not as_json:
            click.echo(
                f"  {rep.asked}/{rep.candidates} asked · project "
                f"{rep.labelled_project} · general {rep.labelled_general}",
                err=True,
            )

    try:
        report = scope_label.label_scopes(
            session, apply=do_apply, limit=limit, batch_size=batch_size,
            endpoint=endpoint, timeout=timeout, progress=progress,
        )
    finally:
        session.close()
    if as_json:
        click.echo(json.dumps(report.as_dict(), ensure_ascii=False, indent=1))
        return
    for row in report.rows:
        link = f"  → {row['link']}" if row["link"] else ""
        click.echo(f"{row['id']}  {row['scope']:<7}  {row['title']}{link}")
    verb = "labelled" if do_apply else "would label"
    click.echo(
        f"{verb}: {report.labelled_project} project, {report.labelled_general} "
        f"general of {report.candidates} unlabelled ({report.linked} linked; "
        f"{report.unparsed_batches} unparsed, {report.failed_batches} failed batches)"
    )
    if not do_apply:
        click.echo("dry run — add --apply to write")


@click.command("sensitivity")
@click.option("--apply", "do_apply", is_flag=True,
              help="Write the corrected level (default: dry run).")
def sensitivity_cmd(do_apply):
    """Correct notes marked confidential only because a date, an IP address or
    a file name was read as a phone number or an email. Briefings leave
    confidential notes out. Personal notes and levels with another reason stay."""
    from memee.redaction import CONFIDENTIAL, INTERNAL, was_misread
    from memee.storage.audit import log_event
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Memory

    session = get_session(init_db())
    try:
        rows = session.query(Memory).filter(
            Memory.sensitivity == CONFIDENTIAL, Memory.realm != "personal").all()
        wrong = [m for m in rows if was_misread(f"{m.title}\n{m.content or ''}")]
        for m in wrong if do_apply else ():
            m.sensitivity = INTERNAL
            log_event(session, "sensitivity_corrected", m)
        if do_apply:
            session.commit()
    finally:
        session.close()
    click.echo(f"{'[APPLIED]' if do_apply else '[DRY RUN]'} {len(wrong)} of "
               f"{len(rows)} confidential notes hold no contact and are internal.")
    if wrong and not do_apply:
        click.echo("Re-run with --apply to correct them.")
