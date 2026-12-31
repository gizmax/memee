"""``memee sync`` — Inbox sources: pull conversations from tools that never
call Memee themselves.

Claude Desktop has Memee wired as an MCP server, yet the model there makes
zero tool calls; the conversations live at claude.ai and only a pull gets
them out. Everything this group brings in lands in the **staging pen**
(``memee stage list`` / ``memee stage commit``) — never live — so the
operator reviews it in the Inbox first.

\b
  memee sync claude-ai [--dry-run] [--max N]   pull via the claude.ai web API (cookie)
  memee sync claude-export [--dir ~/Downloads] import the official data-export zip
  memee sync status                            configured? last run? last error?
  memee sync schedule install|status|remove    hourly `memee sync claude-ai`
"""

from __future__ import annotations

import sys
from pathlib import Path

import click


def _err(msg: str) -> None:
    click.echo(f"  \033[31m✗\033[0m {msg}", err=True)


def _ok(msg: str) -> None:
    click.echo(f"  \033[32m✓\033[0m {msg}")


def _dim(msg: str) -> None:
    click.echo(f"    \033[2m{msg}\033[0m")


def _dry_line(summary) -> str:
    return summary.summary_line().replace("Run with --commit to stage them.", "").rstrip()


@click.group("sync")
def sync():
    """Inbox sources — capture conversations from tools that never call Memee.

    Pulled conversations go to the STAGING pen for review, never live.
    Review with `memee stage list`, promote with `memee stage commit`.
    """


@sync.command("claude-ai")
@click.option("--dry-run", is_flag=True,
              help="List what would be pulled and staged; write nothing, "
                   "leave the cursor untouched.")
@click.option("--max", "max_n", type=int, default=None,
              help="Conversations to fetch this run (default "
                   "MEMEE_CLAUDE_PULL_MAX or 50); the rest wait for the next run.")
def sync_claude_ai(dry_run, max_n):
    """Pull new/changed claude.ai conversations into staging.

    \b
    Credential (opt-in, yours to provide — Memee never reads a browser's or
    Claude Desktop's cookie store):
      MEMEE_CLAUDE_SESSION_KEY=<sessionKey>            env var, or
      security add-generic-password -s memee.claude-ai \\
          -a sessionKey -w '<sessionKey>' -U           macOS Keychain

    Incremental: only conversations whose updated_at moved since the last
    run are fetched; anything edited in the last 10 minutes waits. Roll a
    pull back with `memee forget --source import:claude-ai --purge`.
    """
    from memee.engine.import_adapters import claude_ai

    try:
        result = claude_ai.pull(dry_run=dry_run, max_n=max_n)
    except claude_ai.ClaudeAiError as exc:
        _err(f"memee sync claude-ai: {exc}")
        sys.exit(1)

    if not result.configured:
        click.echo(f"  \033[2m-\033[0m {result.message}")
        return

    head = "would pull" if dry_run else "pulled"
    extra = f", {result.truncated} left for next run" if result.truncated else ""
    click.echo(
        f"  claude.ai org {result.org[:8]}…: {result.listed} conversations listed, "
        f"{head} {result.fetched} ({result.unchanged} unchanged, "
        f"{result.recent} still being written{extra})"
    )
    for conv in result.conversations:
        click.echo(f"    • {conv['title'][:70]}  ({conv['turns']} turns)")
    if result.empty:
        _dim(f"{result.empty} fetched conversation(s) had no prose — skipped")

    summary = result.summary
    if summary is not None:
        if dry_run:
            click.echo(f"  would stage: {_dry_line(summary)}")
        else:
            click.echo(f"  {summary.summary_line()}")
        for note in summary.notes:
            _dim(f"note: {note}")
    elif result.fetched == 0:
        _ok("nothing new since the last run.")

    if dry_run:
        _dim(result.message)
        return
    if result.staged:
        noun = "memory" if result.staged == 1 else "memories"
        click.echo(
            f"  {result.staged} claude-ai {noun} in the pen — review with "
            "`memee stage list`, promote with `memee stage commit --all`."
        )
    _dim("roll back: memee forget --source import:claude-ai --purge")


@sync.command("claude-export")
@click.option("--dir", "watch_dir", default="~/Downloads", show_default=True,
              help="Folder to look for the newest claude.ai data-*.zip in.")
@click.option("--dry-run", is_flag=True, help="Count what would be staged; write nothing.")
def sync_claude_export(watch_dir, dry_run):
    """Import the newest claude.ai data-export zip (Settings → Privacy →
    Export data) into staging. The official, cookie-free fallback.

    Remembers the zip's sha256, so re-running over the same file is a no-op.
    Provenance is `import:claude` (same as `memee import claude`).
    """
    from memee.engine.import_adapters import claude_ai

    folder = Path(watch_dir).expanduser()
    found = claude_ai.find_export_zip(folder)
    if found is None:
        click.echo(
            f"  \033[2m-\033[0m no claude.ai export (data-*.zip with conversations.json) "
            f"in {folder}. Request one at claude.ai → Settings → Privacy → Export data."
        )
        return
    try:
        result = claude_ai.import_export_zip(found, dry_run=dry_run)
    except claude_ai.ClaudeAiError as exc:
        _err(f"memee sync claude-export: {exc}")
        sys.exit(1)

    click.echo(f"  export: {found.name}  (sha256 {result.sha256[:12]}…)")
    if result.already_imported:
        _ok(result.message)
        return
    if result.summary is not None:
        if dry_run:
            click.echo(f"  would stage: {_dry_line(result.summary)}")
        else:
            click.echo(f"  {result.summary.summary_line()}")
    if dry_run:
        _dim(result.message)
        return
    _ok(result.message)
    _dim("review: memee stage list · promote: memee stage commit --all")
    _dim("roll back: memee forget --source import:claude --purge")


@sync.command("status")
def sync_status():
    """Is the claude.ai source configured, when did it last run, did it fail?"""
    from memee.engine.import_adapters import claude_ai
    from memee.scheduling import sync_schedule_status

    s = claude_ai.status()
    if s["configured"]:
        _ok(f"claude.ai session key: configured ({s['key_source']})")
    else:
        click.echo(
            "  \033[33m!\033[0m claude.ai session key: not configured — set "
            f"{claude_ai.SESSION_KEY_ENV} or `security add-generic-password -s "
            f"{claude_ai.KEYCHAIN_SERVICE} -a {claude_ai.KEYCHAIN_ACCOUNT} "
            "-w '<sessionKey>' -U`"
        )
    click.echo(
        f"  cursor: {s['tracked_conversations']} conversations tracked across "
        f"{s['orgs']} org(s), {s['exports_imported']} export zip(s) imported"
    )
    _dim(s["cursor_path"])
    if s["last_run"]:
        click.echo(f"  last run: {s['last_run']} ({s['last_kind'] or '?'})")
        if s["last_ok"]:
            _dim(f"last success: {s['last_ok']}")
        summ = s.get("last_summary") or {}
        if summ:
            _dim(", ".join(f"{k}={v}" for k, v in summ.items()))
    else:
        click.echo("  last run: never")
    if s["last_error"]:
        _err(f"last error: {s['last_error']}")

    sched = sync_schedule_status()
    if not sched.get("supported"):
        _dim(f"schedule: unsupported on {sched.get('platform')}")
    elif sched.get("installed"):
        loaded = "" if sched.get("loaded", True) else " (not loaded until next login)"
        click.echo(f"  schedule: {sched.get('schedule') or '?'}{loaded}")
        _dim(f"log: {sched.get('log')}")
    else:
        _dim("schedule: not installed — memee sync schedule install")


@sync.group("schedule")
def sync_schedule():
    """Run `memee sync claude-ai` on a schedule (launchd on macOS, cron on Linux)."""


@sync_schedule.command("install")
@click.option("--every", "every_hours", default=1, show_default=True, type=int,
              help="Interval in hours.")
def sync_schedule_install(every_hours):
    """Install (or refresh) the recurring pull. Idempotent."""
    from memee.scheduling import install_sync_schedule

    result = install_sync_schedule(every_hours=every_hours)
    if result.get("ok"):
        _ok(result["message"])
        _dim(result.get("path") or result.get("line") or "")
    else:
        _err(result["message"])
        sys.exit(1)


@sync_schedule.command("remove")
def sync_schedule_remove():
    """Remove the recurring pull. Idempotent."""
    from memee.scheduling import uninstall_sync_schedule

    result = uninstall_sync_schedule()
    glyph = "\033[32m✓\033[0m" if result.get("ok") else "\033[33m!\033[0m"
    click.echo(f"  {glyph} {result['message']}")
    sys.exit(0 if result.get("ok") else 1)


@sync_schedule.command("status")
def sync_schedule_status_cmd():
    """Show whether the pull is scheduled, and how often."""
    from memee.scheduling import sync_schedule_status

    s = sync_schedule_status()
    if not s.get("supported"):
        click.echo(f"  \033[2m-\033[0m scheduling unsupported on {s.get('platform')} "
                   "— run `memee sync claude-ai` manually")
    elif s.get("installed"):
        loaded = "" if s.get("loaded", True) else "  \033[33m(not loaded until next login)\033[0m"
        _ok(f"scheduled {s.get('schedule') or '?'}{loaded}")
        _dim(s.get("path") or s.get("line", ""))
        _dim(f"log: {s.get('log')}")
    else:
        click.echo("  \033[33m!\033[0m not scheduled — run: memee sync schedule install")
