"""``memee eval`` — offline evaluations of what Memee shows agents.

Registered from ``cli.py`` with one ``cli.add_command(eval_group)`` line; the
engine lives in :mod:`memee.engine.brief_eval`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click


@click.group("eval")
def eval_group():
    """Offline evaluations (read-only against the brain)."""


@eval_group.command("brief")
@click.option("--sample", "-n", type=int, default=150, show_default=True,
              help="Distinct historical hook prompts to replay (0 = all).")
@click.option("--seed", type=int, default=42, show_default=True,
              help="Sampling seed; same seed + same history = same sample.")
@click.option("--since", default="30d", show_default=True,
              help="History window (e.g. 30d, 12h, 2w; empty = all).")
@click.option("--mode", type=click.Choice(["fast", "semantic"]), default="fast",
              show_default=True,
              help="fast = lexical only (what the hook runs); semantic = vectors on.")
@click.option("--budget", type=int, default=200, show_default=True,
              help="Token budget (the UserPromptSubmit hook passes 200).")
@click.option("--db", "db_path", type=click.Path(dir_okay=False), default=None,
              help="SQLite brain to replay against (default: MEMEE_DB_PATH). "
                   "Use a copy: sqlite3 ~/.memee/memee.db \".backup copy.db\".")
@click.option("--transcripts", type=click.Path(file_okay=False), default=None,
              help="Claude Code transcript root used to recover each prompt's "
                   "home project (default ~/.claude/projects).")
@click.option("--cache", "cache_path", type=click.Path(dir_okay=False), default=None,
              help="Verdict cache JSONL (default ~/.memee/eval/brief_judge.jsonl).")
@click.option("--no-judge", is_flag=True,
              help="Replay and print the pairs; call no model, report volume only.")
@click.option("--base-url", default=None, help="Judge endpoint override.")
@click.option("--model", default=None, help="Judge model override.")
@click.option("--workers", type=int, default=2, show_default=True,
              help="Concurrent judge requests.")
@click.option("--wait", "wait_s", type=float, default=0.0, show_default=True,
              help="Seconds to keep re-probing a down judge endpoint before giving up.")
@click.option("--timeout", type=float, default=None,
              help="Seconds per judge request (default MEMEE_SESSION_LLM_TIMEOUT).")
@click.option("--json", "as_json", is_flag=True, help="Print the report as JSON.")
@click.option("--dump", "dump_path", type=click.Path(dir_okay=False), default=None,
              help="Write every (prompt, memory, verdict) pair to this JSONL.")
def eval_brief(sample, seed, since, mode, budget, db_path, transcripts, cache_path,
               no_judge, base_url, model, workers, wait_s, timeout, as_json, dump_path):
    """Precision of the per-prompt briefing, judged by the local LLM.

    \b
    memee eval brief --no-judge                 # volume + the pairs, no model
    memee eval brief --sample 150 --mode fast   # judge what the hook shows today
    memee eval brief --mode semantic --dump b.jsonl

    Replays real UserPromptSubmit prompts from the briefing telemetry through
    the hook's routing path, read-only (nothing is recorded), and asks the
    session-LLM endpoint whether each routed memory would change what an
    agent does. Verdicts are cached, so a rerun after a routing change only
    judges the new pairs. No live endpoint → exit 2, no verdicts invented.
    """
    import time

    from memee.engine import brief_eval as be
    from memee.storage.database import get_engine, init_db_fast

    try:
        window = be.parse_since(since)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--since")

    def err(msg: str) -> None:
        click.echo(msg, err=True)

    endpoint = None
    if not no_judge:
        reasons: list = []
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            reasons.clear()
            endpoint = be.find_judge_endpoint(base_url=base_url, model=model, reasons=reasons)
            if endpoint is not None or time.monotonic() >= deadline:
                break
            err("judge endpoint down, retrying in 30 s: " + "; ".join(reasons))
            time.sleep(min(30.0, max(0.0, deadline - time.monotonic())))
        if endpoint is None:
            err("No live judge endpoint — precision NOT measured. "
                + "; ".join(reasons))
            err("Run with --no-judge for volume numbers, or --wait 600 to wait.")
            sys.exit(2)

    engine = get_engine(Path(db_path)) if db_path else get_engine()
    engine = init_db_fast(engine)

    from memee.storage.database import get_session

    s = get_session(engine)
    try:
        samples, stats = be.sample_prompts(
            s, sample=sample, seed=seed, since=window,
            transcripts=be.transcript_index(transcripts),
        )
    finally:
        s.close()
    if not samples:
        err("No hook prompts found in the briefing telemetry for this window.")
        sys.exit(1)

    replays = be.replay_all(engine, samples, mode=mode, budget=budget)

    verdicts = None
    if endpoint is not None:
        cache = be.VerdictCache(cache_path or be.default_cache_path())

        def progress(done, total):
            if done == total or done % 25 == 0:
                err(f"  judged {done}/{total}")

        verdicts = be.judge(replays, endpoint=endpoint, cache=cache,
                            workers=workers, on_progress=progress, timeout=timeout)

    meta = {"mode": mode, "sample": sample, "seed": seed, "since": since or "all",
            "budget": budget, "judge_model": getattr(endpoint, "model", None),
            **{k: v for k, v in stats.items()}}
    report = be.build_report(replays, verdicts, meta=meta)

    if dump_path:
        with open(dump_path, "w", encoding="utf-8") as fh:
            for row in be.iter_pairs(replays, verdicts):
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    if no_judge and not as_json:
        for r in replays:
            if not r.routed:
                continue
            click.echo(f"\n> {r.sample.prompt[:140]!r}  [{r.sample.project_source}: "
                       f"{Path(r.sample.project_path).name if r.sample.project_path else '-'}]")
            for b in r.routed:
                click.echo(f"    {b.layer:<4} {b.scope:<8} [mem:{b.ref}] {b.title[:90]}")
        click.echo("")

    if as_json:
        click.echo(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        click.echo(be.format_report(report))


@eval_group.command("quiet")
@click.option("--percent", type=int, default=50, show_default=True,
              help="The MEMEE_BRIEF_QUIET_PERCENT the hook ran with.")
@click.option("--days", type=float, default=14, show_default=True)
@click.option("--json", "as_json", is_flag=True)
def eval_quiet(percent, days, as_json):
    """Compare conversations that got notes on every prompt with those that
    got only the opening briefing (Claude Code transcripts on this machine)."""
    from memee.engine.quiet_eval import compare
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        groups = compare(session, percent=percent, days=days)
    finally:
        session.close()
    if as_json:
        click.echo(json.dumps(groups, indent=2))
        return
    click.echo(f"{'':<8}{'convs':>7}{'prompts':>9}{'asked':>8}{'used/conv':>11}{'corr/100p':>11}")
    for name, g in groups.items():
        n, p = g["conversations"] or 1, g["prompts"] or 1
        click.echo(f"{name:<8}{g['conversations']:>7}{g['prompts']:>9}{g['asked'] / n:>8.0%}"
                   f"{g['used'] / n:>11.2f}{100 * g['corrections'] / p:>11.1f}")
    if min(g["conversations"] for g in groups.values()) < 30:
        click.echo("Fewer than 30 conversations in a group: too early to tell.")


@eval_group.command("briefing")
@click.option("--sample", "-n", type=int, default=30, show_default=True)
@click.option("--days", type=float, default=14, show_default=True)
@click.option("--seed", type=int, default=7, show_default=True)
@click.option("--modes", default="off,rule,model", show_default=True,
              help="off = search order, rule = 4 warnings + 4 others, model = MEMEE_BRIEF_PICK_*.")
@click.option("--base-url", default=None, help="Judge endpoint override.")
@click.option("--model", default=None, help="Judge model override.")
@click.option("--json", "as_json", is_flag=True)
def eval_briefing(sample, days, seed, modes, base_url, model, as_json):
    """Usefulness of the briefing at the start of a task, on real past tasks.

    Run it on a copy of the brain (MEMEE_DB_PATH). The judge is the
    session-LLM endpoint; it should not be the model that picks the notes.
    """
    from memee.engine import brief_pick
    from memee.engine import briefing_eval as ev
    from memee.engine.brief_eval import find_judge_endpoint
    from memee.storage.database import init_db

    chosen = [m.strip() for m in modes.split(",") if m.strip()]
    if not chosen or any(m not in brief_pick.MODES for m in chosen):
        raise click.BadParameter(f"use {', '.join(brief_pick.MODES)}", param_hint="--modes")
    pickers = brief_pick.endpoints()
    if "model" in chosen and not pickers:
        chosen.remove("model")
        click.echo("No picking model configured (MEMEE_BRIEF_PICK_BASE_URL).", err=True)
    reasons: list = []
    endpoint = find_judge_endpoint(base_url=base_url, model=model, reasons=reasons)
    if endpoint is None:
        raise click.ClickException("no judge model answers: " + "; ".join(reasons))
    if "model" in chosen and endpoint.model == pickers[0][0].model:
        click.echo("Warning: the judge is the model that picks; it will flatter itself.", err=True)
    rows = ev.replay(init_db(), ev.collect_tasks(days=days), chosen, sample=sample, seed=seed)
    errors = ev.judge(rows, endpoint)
    if errors:
        click.echo(f"{len(errors)} judge requests failed, first: {errors[0]}", err=True)
    if not any(row["scores"] for row in rows):
        raise click.ClickException("nothing was judged")
    result = ev.report(rows, chosen)
    if as_json:
        click.echo(json.dumps(result, indent=2))
        return
    click.echo(f"{'':<7}{'shown':>7}{'useful':>8}{'off topic':>11}{'helped':>9}{'unjudged':>10}")
    for mode, r in result.items():
        helped = f"{r['helped']}/{r['tasks']}"
        click.echo(f"{mode:<7}{r['shown']:>7.1f}{r['useful']:>8.2f}{r['off_topic']:>11.0%}"
                   f"{helped:>9}{r['unjudged']:>10}")
