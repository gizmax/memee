"""``memee project merge`` — fold a duplicate project row into the real one.

Lives in its own module so the ``project`` group in ``cli.py`` only gains a
one-line ``add_command`` (same pattern as ``cli_capture`` / ``cli_sync``).

\b
  memee project merge /TILEDUO ~/projects/TILEDUO           dry run
  memee project merge /TILEDUO ~/projects/TILEDUO --apply   do it

A project is named by id, id prefix (≥ 6 chars), stored path, or a unique
name; duplicated names are ambiguous on purpose — pass the path.
"""

from __future__ import annotations

import json
import sys

import click


def _describe(p) -> str:
    return f"{p.name}  {p.path or '-'}  [{p.id[:8]}]"


@click.command("merge")
@click.argument("source")
@click.argument("target")
@click.option("--apply", "apply_", is_flag=True,
              help="Write the merge. Without it nothing is changed (dry run).")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable report.")
def project_merge(source, target, apply_, as_json):
    """Merge project SOURCE into TARGET (dry run unless --apply).

    Moves memory links (no duplicates), validations, tags, validation-breadth
    fields, behavioural-evidence keys and path-keyed rows (sessions, context
    blobs, learn queue, episodes) onto TARGET, then deletes SOURCE. Each moved
    link is written to the audit log as ``project_merge``.
    """
    from memee.storage.database import get_session, init_db
    from memee.storage.projects import (
        ProjectLookupError,
        lookup_for_merge,
        merge_projects,
    )

    session = get_session(init_db())
    try:
        try:
            src = lookup_for_merge(session, source)
            dst = lookup_for_merge(session, target)
            rep = merge_projects(session, src, dst, apply=apply_)
        except ProjectLookupError as exc:
            click.echo(f"  \033[31m✗\033[0m {exc}", err=True)
            sys.exit(2)
        if apply_:
            session.commit()
        else:
            session.rollback()

        if as_json:
            out = rep.as_dict()
            out["source"] = {"id": rep.source_id, "name": src.name, "path": src.path}
            out["target"] = {"id": rep.target_id, "name": dst.name, "path": dst.path}
            click.echo(json.dumps(out, ensure_ascii=False))
            return

        mode = "MERGED" if apply_ else "DRY RUN"
        click.echo(f"=== PROJECT MERGE ({mode}) ===")
        click.echo(f"  from: {_describe(src)}")
        click.echo(f"  into: {_describe(dst)}")
        click.echo(f"  memory links moved:      {rep.links_moved}")
        click.echo(f"  already linked (dropped): {rep.links_duplicate}")
        click.echo(f"  validations repointed:   {rep.validations_repointed}")
        click.echo(f"  breadth fields rewritten: {rep.breadth_rewritten}"
                   f" ({rep.breadth_collapsed} collapsed)")
        click.echo(f"  behavioural evidence:    {rep.behavioral_rewritten}")
        if rep.tags_added:
            click.echo(f"  tags added:              {', '.join(rep.tags_added)}")
        for label, n in sorted(rep.path_rewrites.items()):
            click.echo(f"  {label + ' path':24s} {n}")
        if not apply_:
            click.echo("  Nothing written. Re-run with --apply to merge.")
    finally:
        session.close()
