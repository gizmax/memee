"""``memee consolidate`` — variants of one rule become one rule.

Registered from ``cli.py``; the engine is :mod:`memee.engine.consolidate`.
"""

from __future__ import annotations

import json

import click


@click.group("consolidate", invoke_without_command=True)
@click.option("--apply", "do_apply", is_flag=True,
              help="Write the rules (default: dry run, nothing written).")
@click.option("--limit", "-n", type=int, default=0, show_default=True,
              help="Ask about at most this many clusters (0 = all).")
@click.option("--min-cos", type=float, default=None,
              help="Cosine a variant needs to its cluster's seed (default 0.80).")
@click.option("--timeout", type=float, default=240.0, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Print the full report as JSON.")
@click.pass_context
def consolidate_group(ctx, do_apply, limit, min_cos, timeout, as_json):
    """Find clusters of lessons that are variants of one rule and ask the
    local LLM to write that rule. The variants keep their text and stay
    searchable; they leave the briefing, where the rule speaks for them.
    Uses the session-LLM endpoint (MEMEE_SESSION_LLM_*)."""
    if ctx.invoked_subcommand is not None:
        return
    from memee.engine import consolidate
    from memee.storage.database import get_session, init_db

    endpoint = consolidate.live_endpoint()
    if endpoint is None:
        raise click.ClickException("no session-LLM endpoint is reachable")
    session = get_session(init_db())

    def progress(rep):
        if not as_json:
            click.echo(f"  {rep.asked}/{rep.clusters} clusters · {rep.rules} rules", err=True)

    try:
        report = consolidate.consolidate(
            session, apply=do_apply, limit=limit, min_cos=min_cos,
            endpoint=endpoint, timeout=timeout, progress=progress,
        )
    finally:
        session.close()
    if as_json:
        click.echo(json.dumps(report.as_dict(), ensure_ascii=False, indent=1))
        return
    for row in report.rows:
        if not row.get("rule"):
            click.echo(f"\n— no rule ({row['size']} notes): {row['titles'][0]}")
            continue
        d = row["derivations"]
        click.echo(
            f"\n● {row['rule']}  [{row['type']}, {row['scope']}; "
            f"{d['sessions']} sessions, {d['days']} days, {d['projects']} projects]"
        )
        click.echo(f"  {row['content']}")
        for mid, title in zip(row["members"], row["member_titles"]):
            click.echo(f"    ← {mid}  {title}")
    verb = "wrote" if do_apply else "would write"
    click.echo(
        f"\n{verb}: {report.rules} rules over {report.members_folded} notes; "
        f"{report.no_rule} clusters without a rule of {report.clusters} "
        f"({report.unparsed} unparsed, {report.failed} failed)"
    )
    if not do_apply:
        click.echo("dry run — add --apply to write")


@consolidate_group.command("undo")
@click.argument("rule_id")
def consolidate_undo_cmd(rule_id):
    """Deprecate a consolidated rule and return its variants to the briefing."""
    from memee.cli import _find_memory
    from memee.engine import consolidate
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        rule = _find_memory(session, rule_id)
        if rule is None:
            raise click.ClickException(f"no memory matches {rule_id}")
        try:
            released = consolidate.undo(session, rule)
        except ValueError as exc:
            raise click.ClickException(str(exc))
        session.commit()
    finally:
        session.close()
    click.echo(f"undone: {released} notes returned to the briefing")
