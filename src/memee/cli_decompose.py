"""``memee decompose`` — split consolidated import blobs into atomic memories.

Registered from ``cli.py`` with one ``cli.add_command(decompose)`` line; the
engine lives in :mod:`memee.engine.decompose`.
"""

from __future__ import annotations

import os

import click


@click.command("decompose")
@click.option("--llm", is_flag=True, default=False,
              help="Extract atomic statements with the local LLM "
                   "(oMLX/Ornith, OpenAI-compatible); falls back to the "
                   "heuristic splitter on any failure.")
@click.option("--dry-run", is_flag=True, default=False,
              help="Show what each blob would become; write nothing.")
@click.option("--limit", type=int, default=None,
              help="Decompose at most N blobs this run.")
@click.option("--brain", default=None,
              help="Brain namespace to operate on (sets MEMEE_BRAIN).")
def decompose(llm, dry_run, limit, brain):
    """Turn "consolidated" import blobs into atomic memories.

    \b
    memee decompose --dry-run     # per blob: children it would mint + titles
    memee decompose               # heuristic split, parent becomes an index
    memee decompose --llm         # local LLM extracts the statements

    Each "Key decision" bullet becomes a decision memory, each fact an
    observation, each lesson a lesson; the "Recurring themes" word-bag and
    the conversation list never become memories. Children keep the blob's
    import:*/project:* tags, gain ``derived``, and link back with part_of.
    The parent turns into an index (tag ``index``) the briefing never routes.
    """
    if brain:
        os.environ["MEMEE_BRAIN"] = brain

    from memee.engine.decompose import decompose_all
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        summary = decompose_all(session, use_llm=llm, dry_run=dry_run, limit=limit)
        if dry_run:
            session.rollback()
        else:
            session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    mode = "dry-run (nothing written)" if dry_run else "written"
    brain_label = os.environ.get("MEMEE_BRAIN", "default")
    click.echo(f"Decompose — {mode} · brain '{brain_label}':")
    if not summary.blobs:
        click.echo("  No consolidated blobs found.")
        return

    for r in summary.results:
        if r.error:
            click.echo(f"  \033[31m✗\033[0m {r.parent_title} — failed: {r.error}")
            continue
        if r.skipped:
            click.echo(f"  · {r.parent_title} — skipped ({r.reason})")
            continue
        if dry_run:
            via = "llm" if r.used_llm else "heuristic"
            click.echo(f"  → {r.parent_title} — would mint {len(r.planned)} ({via})")
            for st in r.planned:
                click.echo(f"      [{st.memory_type}] {st.title}")
            if r.theme_tags:
                click.echo(f"      tags from themes: {', '.join(r.theme_tags)}")
        else:
            extra = []
            if r.merged:
                extra.append(f"{r.merged} merged")
            if r.rejected:
                extra.append(f"{r.rejected} rejected by gate")
            if r.already_present:
                extra.append(f"{r.already_present} already present")
            tail = f" ({'; '.join(extra)})" if extra else ""
            click.echo(f"  \033[32m✓\033[0m {r.parent_title} → {r.minted} atomic memories{tail}")

    click.echo("")
    click.echo(f"  Blobs:      {summary.blobs}")
    click.echo(f"  Decomposed: {summary.decomposed}")
    click.echo(f"  Children:   {summary.minted}"
               + (f"  (merged {summary.merged}, rejected {summary.rejected})"
                  if (summary.merged or summary.rejected) else ""))
    if summary.skipped:
        click.echo(f"  Skipped:    {summary.skipped}")
    if summary.failed:
        click.echo(f"  Failed:     {summary.failed}")
