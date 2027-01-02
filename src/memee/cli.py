"""Memee CLI — institutional memory for AI agent companies."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import click

from memee import serve_http as serve_http_mod
from memee.config import settings


def _print_version_and_exit(ctx, param, value):
    """Click ``--version`` callback.

    Prints version + install path + (when relevant) a generic "run memee
    doctor" hint. Deliberately does NOT scan PATH for shadowed installs:
    when 2+ memee binaries are on PATH, the PATH scan subprocess-calls
    every one of them with ``--version``, which itself re-entered this
    callback and re-scanned PATH → recursive fork-bomb (v2.4.6 live-
    install bug, "dozens of stuck memee --version processes").

    The PATH-scan + shadow-install diagnosis now lives exclusively in
    ``memee doctor`` (a single, intentional invocation). A short hint
    here points users at it when this binary looks like it isn't running
    out of a pipx venv.

    Layer B safety: if a future caller still wants to use
    ``_query_version`` from the doctor (it does, when the user actually
    runs ``memee doctor``), the subprocess is invoked with the env var
    ``MEMEE_SKIP_INSTALL_SCAN=1``. We honour that here too: if we're
    running as a probe from another memee, we ONLY print the version line
    and bail before any I/O.
    """
    if not value or ctx.resilient_parsing:
        return

    from memee import __version__

    # Recursion guard — if we're being invoked from _query_version (or any
    # other context that doesn't want a full version block), print just
    # the parseable version line and exit. This is the structural fix for
    # the fork-bomb: regardless of how many memees are on PATH, none of
    # them recurse when the env var is set.
    if os.environ.get("MEMEE_SKIP_INSTALL_SCAN") == "1":
        click.echo(f"memee {__version__}")
        ctx.exit()

    # Resolve where THIS python imported memee from. No PATH walk — that
    # was the fork-bomb.
    try:
        import memee as _memee_pkg
        installed = os.path.dirname(os.path.abspath(_memee_pkg.__file__))
    except Exception:
        installed = "<unknown>"

    click.echo(f"memee {__version__}")
    click.echo(f"  installed: {installed}")
    click.echo(f"  binary:    {sys.executable}")

    # Generic hint: if this isn't a pipx install AND there's no user-pip
    # shim on PATH pointing at the current site-packages, point at the
    # doctor for a real PATH scan. We never scan PATH from here.
    if "pipx" not in sys.executable:
        local_shim = Path.home() / ".local" / "bin" / "memee"
        if not local_shim.exists():
            click.echo("")
            click.echo("  Run: memee doctor   for install diagnostics")

    # Update notice — same passive channel as the hook briefing. Cached for
    # 24h, silent on failure, killable via MEMEE_NO_UPDATE_CHECK=1. Lives
    # below the install info so the version line itself is parseable.
    try:
        from memee.update_check import check, format_notice

        notice = format_notice(check())
        if notice:
            click.echo("")
            click.echo(f"  {notice}")
    except Exception:
        pass

    ctx.exit()


@click.group()
@click.option("--org", default=None, help="Organization name override")
@click.option("--brain", default=None,
              help="Active brain namespace (sets MEMEE_BRAIN; default 'default').")
@click.option(
    "--version", is_flag=True, expose_value=False, is_eager=True,
    callback=_print_version_and_exit,
    help="Show version, install location, and any shadowed installs on PATH.",
)
@click.pass_context
def cli(ctx, org, brain):
    """Memee — Your agents forget. Memee doesn't."""
    # Set MEMEE_BRAIN before any DB call so current_brain_id() sees it.
    if brain:
        os.environ["MEMEE_BRAIN"] = brain
    ctx.ensure_object(dict)
    ctx.obj["org"] = org or settings.org_name


# ── Init ──


@cli.command()
@click.argument("mode", required=False, default=None,
                type=click.Choice(["solo", "join", "team", None]))
@click.option(
    "--no-hooks", is_flag=True,
    help="Wire MCP only — skip the SessionStart/UserPromptSubmit/Stop/SessionEnd hooks "
         "that make Memee fully automatic. Default: hooks on.",
)
@click.option(
    "--dry-run", is_flag=True,
    help="Show what setup would change without writing any files.",
)
@click.option(
    "--ignore-multi-install", is_flag=True,
    help="Run setup even when multiple memee binaries are on PATH. "
         "Use only if you know which one is active and accept the risk "
         "that hooks will fire whichever the shell resolves first.",
)
def setup(mode, no_hooks, dry_run, ignore_multi_install):
    """Interactive setup wizard with beautiful terminal UI."""
    # Pre-flight: setup writes hooks into ~/.claude/settings.json that
    # invoke ``memee`` on every session. If two binaries are on PATH we
    # have no idea which one will fire — and the most likely one is the
    # *older* shadowing install, which won't have the hook code at all.
    # Refuse cleanly rather than ship a broken wire-up.
    if not ignore_multi_install:
        from memee.doctor import (
            _install_kind_label,
            detect_memee_installs,
        )
        installs = detect_memee_installs()
        if len(installs) > 1:
            click.echo(
                "\033[31m✗\033[0m Setup refused. Multiple `memee` "
                "installations on PATH:"
            )
            for i, inst in enumerate(installs):
                tag = "[active]" if i == 0 else "[shadowed]"
                ver = inst.get("version") or "?"
                kind = _install_kind_label(inst["install_kind"])
                click.echo(f"    {inst['path']}  v{ver}  {kind}  {tag}")
            click.echo("")
            click.echo(
                "  Resolve this first (run \033[36mmemee doctor\033[0m for "
                "specific cleanup commands), then re-run \033[36mmemee "
                "setup\033[0m."
            )
            click.echo(
                "  Or pass \033[2m--ignore-multi-install\033[0m if you "
                "know what you're doing."
            )
            sys.exit(1)

    # The installer reads these via module-level globals so the wizard's
    # rich UI can decide whether to advertise the automatic experience or
    # the MCP-only one.
    from memee import installer as _installer

    _installer.SETUP_FLAGS = {"no_hooks": no_hooks, "dry_run": dry_run}

    from memee.installer import run_setup, _setup_solo, _setup_join, _setup_team_lead, _clear

    if mode == "solo":
        _clear()
        from memee.installer import LOGO, TAGLINE
        print(LOGO)
        print(TAGLINE)
        _setup_solo()
    elif mode == "join":
        _clear()
        from memee.installer import LOGO, TAGLINE
        print(LOGO)
        print(TAGLINE)
        _setup_join()
    elif mode == "team":
        _clear()
        from memee.installer import LOGO, TAGLINE
        print(LOGO)
        print(TAGLINE)
        _setup_team_lead()
    else:
        run_setup()


@cli.command()
@click.option(
    "--fix", is_flag=True,
    help="Repair what the check found: wire MCP configs, hooks, standing "
         "instructions and the persona. Without it doctor writes nothing.",
)
@click.option("--no-fix", is_flag=True, hidden=True,
              help="Report only (the default since 2026-12).")
@click.option(
    "--no-hooks", is_flag=True,
    help="Wire MCP only — don't install SessionStart/UserPromptSubmit/"
         "Stop/SessionEnd hooks.",
)
@click.option(
    "--uninstall-hooks", is_flag=True,
    help="Remove Memee-installed hooks (leaves user's other hooks intact).",
)
@click.option(
    "--dry-run", is_flag=True,
    help="Show what doctor would change without writing any files.",
)
@click.option(
    "--ignore-multi-install", is_flag=True,
    help="Suppress the multi-install warning. Doctor still scans, but no "
         "warning is added to the issues list — for users who genuinely "
         "want two memee binaries side by side.",
)
@click.option(
    "--yes", "-y", "assume_yes", is_flag=True,
    help="Skip the confirmation prompt before destructive auto-fixes "
         "(currently: removing a shadowing memee install). Implied in "
         "non-interactive shells.",
)
@click.option(
    "--smoke", is_flag=True,
    help="Run an end-to-end probe (record → search → brief → delete) "
         "that exercises the pipeline a real session uses. Surfaces "
         "FTS5/embedding/DB failures that config-only checks miss.",
)
@click.option(
    "--fix-hooks", is_flag=True,
    help="Rewrite the Claude Code (and compatible) hooks block, "
         "collapsing duplicate Memee entries left by pre-v2.0.1 installs. "
         "Equivalent to `memee setup --no-mcp` for the hooks layer.",
)
@click.option(
    "--fix-schedule", is_flag=True,
    help="Install the nightly `memee dream` schedule if it is missing "
         "(launchd on macOS, cron on Linux). Not part of the default "
         "--fix: it writes a standing background job.",
)
def doctor(
    fix, no_fix, no_hooks, uninstall_hooks, dry_run, ignore_multi_install,
    assume_yes, smoke, fix_hooks, fix_schedule,
):
    """Health check: scan system, detect AI tools, report problems.

    Read-only by default. ``--fix`` repairs; ``--fix-hooks``,
    ``--fix-schedule`` and ``--uninstall-hooks`` each write only their part.
    """
    from memee.doctor import (
        _can_safely_remove,
        _install_kind_label,
        detect_memee_installs,
        print_doctor_report,
        run_doctor,
    )

    # Pre-flight: when we're about to run a destructive multi-install fix
    # in an interactive TTY, ask once. Non-TTY (CI, piped) skips the prompt
    # — same convention as ``doctor``'s existing MCP-config auto-fix.
    auto_fix = fix and not no_fix
    if not (auto_fix or fix_hooks or fix_schedule or uninstall_hooks):
        dry_run = True
    skip_install_fix = ignore_multi_install
    if auto_fix and not skip_install_fix and not dry_run:
        installs = detect_memee_installs()
        if len(installs) > 1:
            ok, _ = _can_safely_remove(installs[0], installs[1:])
            if ok and sys.stdin.isatty() and not assume_yes:
                active = installs[0]
                target = installs[1]
                click.echo(
                    "\033[33m!\033[0m Two memee installs on PATH. "
                    "Doctor wants to remove the active one:"
                )
                click.echo(
                    f"    \033[1mremove\033[0m: {active['path']}  "
                    f"v{active.get('version') or '?'}  "
                    f"({_install_kind_label(active['install_kind'])})"
                )
                click.echo(
                    f"    \033[1mkeep\033[0m:   {target['path']}  "
                    f"v{target.get('version') or '?'}  "
                    f"({_install_kind_label(target['install_kind'])})"
                )
                if not click.confirm("  Proceed?", default=False):
                    skip_install_fix = True

    # --fix-hooks forces the hooks install path even when --no-hooks is set.
    # The install path runs merge_hooks(), which v2.4.7 now recognises and
    # collapses unmarked pre-v2.0.1 Memee entries.
    install_hooks_flag = (
        (dry_run or auto_fix) and not no_hooks and not uninstall_hooks
    ) or fix_hooks
    results = run_doctor(
        auto_fix=auto_fix,
        install_hooks=install_hooks_flag,
        uninstall_hooks=uninstall_hooks and not fix_hooks,
        dry_run=dry_run,
        skip_install_fix=skip_install_fix,
        fix_schedule=fix_schedule,
    )
    if ignore_multi_install:
        results["issues"] = [
            i for i in results.get("issues", [])
            if i.get("type") != "multi_install"
        ]
    # v2.2.5: dependency manifest + optional end-to-end smoke probe.
    # Manifest always runs (cheap); smoke is opt-in to keep doctor fast
    # by default. Both bolt onto the existing results dict so the report
    # layer stays the one place that handles formatting.
    from memee.doctor import get_dep_manifest
    results["dep_manifest"] = get_dep_manifest()
    if smoke:
        from memee.doctor import run_smoke_probe
        results["smoke"] = run_smoke_probe()
    print_doctor_report(results)


@cli.command()
@click.pass_context
def init(ctx):
    """Initialize Memee database and organization."""
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Organization

    engine = init_db()
    session = get_session(engine)

    org_name = ctx.obj["org"]
    existing = session.query(Organization).filter_by(name=org_name).first()
    if existing:
        click.echo(f"Organization '{org_name}' already exists. DB: {settings.db_path}")
        return

    org = Organization(name=org_name)
    session.add(org)
    session.commit()
    click.echo(f"Memee initialized. Org: {org_name}, DB: {settings.db_path}")


# ── Record ──


@cli.command()
@click.argument(
    "type",
    type=click.Choice(["pattern", "decision", "anti_pattern", "lesson", "observation"]),
)
@click.argument("title")
@click.option("--content", "-c", default="", help="Full content of the memory")
@click.option("--tags", "-t", default="", help="Comma-separated tags")
@click.option("--project", "-p", default="", help="Project path to link")
@click.option(
    "--authoritative", "--pin", "is_authoritative", is_flag=True,
    help=(
        "Mark as authoritative (v2.3.1): the router's Layer 0.5 always "
        "surfaces matching authoritative memories in briefings regardless "
        "of similarity score. Use for policies, personas, hard org rules."
    ),
)
@click.option(
    "--stage", "staged", is_flag=True,
    help=(
        "Record into the staging pen instead of the live knowledge base. "
        "The quality gate still runs (validation, dedup, scoring) but the "
        "memory is invisible to briefings, search, propagation and dream "
        "until `memee stage commit`."
    ),
)
@click.option(
    "--realm", type=click.Choice(["professional", "personal", "project"]),
    default=None,
    help="Memory realm (F1). Omit to auto-classify from content.",
)
@click.option(
    "--sensitivity",
    type=click.Choice(["public", "internal", "confidential", "secret"]),
    default=None,
    help="Sensitivity tier (F1). Omit to auto-classify.",
)
def record(type, title, content, tags, project, is_authoritative, staged,
           realm, sensitivity):
    """Record a new memory to organizational knowledge base."""
    from memee.engine.embeddings import write_time_embedding_ok
    from memee.engine.quality_gate import merge_duplicate, run_quality_gate
    from memee.provenance import stamp
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Memory
    from memee.storage.realms import is_hard_blocked
    from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED

    engine = init_db()
    session = get_session(engine)

    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
    actual_content = content or title

    if is_hard_blocked(f"{title}\n{actual_content}"):
        click.echo(
            "Rejected: content contains identity-document, criminal/immigration, "
            "or credential material that Memee never stores."
        )
        return

    # Quality gate. ``memee record`` is a short-lived, one-shot process (a
    # hook or a quick CLI call) — only run the write-time semantic-dedup
    # probe (which loads the embedding model) when this process has opted in
    # or the model is already warm; otherwise the row is left unembedded and
    # picked up by the nightly dream backfill / `memee embed`.
    gate = run_quality_gate(
        session, title, actual_content, tag_list, type, source="human",
        check_semantic=write_time_embedding_ok(), project=project,
    )

    if not gate.accepted and gate.merged:
        existing = session.get(Memory, gate.merged_id)
        if existing:
            merge_duplicate(
                session, existing, actual_content, tag_list,
                new_title=title, similarity=gate.dedup_similarity,
            )
            click.echo(f"Merged into existing: {existing.title} (id: {existing.id[:8]}...)")
            return

    if not gate.accepted and gate.flagged and gate.reason == "large_cluster_manual_review":
        click.echo(
            f"Flagged for manual review (large cluster): {'; '.join(gate.issues)}"
        )
        return

    if not gate.accepted:
        click.echo(f"Rejected: {'; '.join(gate.issues)}")
        return

    if gate.flagged:
        click.echo(f"Warning: {'; '.join(gate.issues)}")

    memory = Memory(
        type=type,
        title=title,
        content=actual_content,
        tags=tag_list,
        confidence_score=gate.initial_confidence,
        source_type=gate.source_type,
        quality_score=gate.quality_score,
        is_authoritative=bool(is_authoritative),
        status=STATUS_STAGED if staged else STATUS_ACTIVE,
        realm=realm,
        sensitivity=sensitivity,
    )
    if gate.embedding:
        # The gate already computed this while probing for a semantic
        # duplicate — reuse it so the row starts embedded instead of
        # waiting for `memee embed` or the next dream cycle.
        memory.embedding = gate.embedding
    stamp(memory)
    # F1: classify realm + sensitivity when the caller didn't pin them.
    from memee import plugins
    plugins.call("on_record", memory)
    # F4: enforce edition policy (e.g. Pro disables the personal realm org-wide).
    ok, reason = plugins.check_write_allowed(memory, session)
    if not ok:
        click.echo(f"Rejected: {reason}")
        return
    session.add(memory)
    session.flush()  # need memory.id before sync_memory_tags

    # Keep the MemoryTag index in sync. Without this the router's pinned
    # "global policy" branch treats this row as scope-less (no MemoryTag
    # entry) even though its JSON tags are populated — leaking a python-
    # tagged pin into a react task. v2.4.14 fix.
    from memee.engine.tag_index import sync_memory_tags
    sync_memory_tags(session, memory)

    if project:
        _link_memory_to_project(session, memory, project)

    # Audit (v2.4.20 — plan 2.3): same transaction as the memory.
    from memee.storage.audit import ACTION_RECORD, log_event
    log_event(session, ACTION_RECORD, memory)

    session.commit()
    pin_tag = " [pinned]" if is_authoritative else ""
    stage_tag = " [staged]" if staged else ""
    click.echo(
        f"Recorded [{type}] {title}{pin_tag}{stage_tag} (id: {memory.id[:8]}...)"
    )
    if tag_list:
        click.echo(f"  Tags: {', '.join(tag_list)}")
    click.echo(f"  Confidence: {gate.initial_confidence:.0%} | Quality: {gate.quality_score:.1f}/5")
    if staged:
        click.echo(
            "  Staged: invisible to briefings and search until "
            f"`memee stage commit {memory.id[:8]}`."
        )


# ── Search ──


@cli.command()
@click.argument("query")
@click.option("--type", "-t", "memory_type", default=None, help="Filter by memory type")
@click.option("--tags", default="", help="Comma-separated tags to boost")
@click.option("--limit", "-n", default=10, help="Max results")
@click.option(
    "--include-staged", is_flag=True,
    help="Also return memories still in the staging pen, marked [staged].",
)
@click.option(
    "--include-personal", is_flag=True,
    help="Include personal-realm memories (withheld by default).",
)
@click.option(
    "--max-sensitivity",
    type=click.Choice(["public", "internal", "confidential", "secret"]),
    default=None,
    help="Ceiling for sensitivity tier (default: owner sees all).",
)
def search(query, memory_type, tags, limit, include_staged,
           include_personal, max_sensitivity):
    """Search organizational memory."""
    from memee.engine.search import search_memories
    from memee.storage.database import get_session, init_db
    from memee.storage.staging import is_staged

    engine = init_db()
    session = get_session(engine)

    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None

    results, event_id = search_memories(
        session, query, tags=tag_list, memory_type=memory_type, limit=limit,
        return_event_id=True, include_staged=include_staged,
        include_personal=include_personal, max_sensitivity=max_sensitivity,
    )

    if not results:
        click.echo("No memories found.")
        if event_id:
            click.echo(f"  query_event_id: {event_id}")
        return

    for i, r in enumerate(results, 1):
        m = r["memory"]
        score = r["total_score"]
        mat = m.maturity.upper()[:3]
        conf = f"{m.confidence_score:.0%}"
        tags_str = ", ".join(m.tags) if m.tags else ""
        stage_tag = " [staged]" if is_staged(m) else ""
        click.echo(f"  {i}. [{mat}|{conf}] {m.title}{stage_tag}")
        click.echo(f"     Type: {m.type} | Score: {score:.3f} | ID: {m.id[:8]}")
        if tags_str:
            click.echo(f"     Tags: {tags_str}")

    # v2.4.16: surface the event id so `memee feedback <event_id> <memory_id>`
    # is one keystroke away — the docstring on `feedback` already promises
    # this id is "printed by memee search". Suppressed when telemetry is
    # off (event_id is None) to avoid printing a confusing blank line.
    if event_id:
        click.echo(f"\n  query_event_id: {event_id}")
        click.echo(
            "  (use `memee feedback EVENT_ID MEMORY_ID` to mark which you used)"
        )


# ── Suggest ──


@cli.command()
@click.option("--context", "-c", required=True, help="Current task context")
@click.option("--tags", "-t", default="", help="Comma-separated tags")
@click.option("--limit", "-n", default=5, help="Max suggestions")
def suggest(context, tags, limit):
    """Get cross-project suggestions for current context."""
    from memee.engine.search import search_memories
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None

    results = search_memories(session, context, tags=tag_list, limit=limit)

    if not results:
        click.echo("No suggestions found for this context.")
        return

    click.echo(f"Suggestions for: {context[:60]}...")
    for i, r in enumerate(results, 1):
        m = r["memory"]
        click.echo(
            f"  {i}. [{m.maturity}|{m.confidence_score:.0%}] {m.title}"
        )
        if m.content and m.content != m.title:
            click.echo(f"     {m.content[:100]}")


# ── Decide ──


@cli.command()
@click.argument("chosen")
@click.option("--over", "alternatives", required=True, help="Rejected alternatives, comma-separated")
@click.option("--reason", "-r", default="", help="Why this was chosen")
@click.option("--project", "-p", default="", help="Project path")
@click.option(
    "--stage", "staged", is_flag=True,
    help="Record into the staging pen (see `memee stage --help`).",
)
@click.option("--replaces", default="", metavar="IDS",
              help="Older decision(s) this one replaces, comma-separated ids.")
def decide(chosen, alternatives, reason, project, staged, replaces):
    """Record a technical decision: why X over Y."""
    from memee.provenance import stamp
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Decision, Memory, MemoryType
    from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED

    engine = init_db()
    session = get_session(engine)

    alt_list = [
        {"name": a.strip(), "reason_rejected": ""}
        for a in alternatives.split(",")
        if a.strip()
    ]

    memory = Memory(
        type=MemoryType.DECISION.value,
        title=f"Decision: {chosen} over {alternatives}",
        content=reason or f"Chose {chosen} over {alternatives}",
        status=STATUS_STAGED if staged else STATUS_ACTIVE,
    )
    stamp(memory)
    from memee import plugins as _plugins
    _plugins.classify_memory(memory)
    _ok, _reason = _plugins.check_write_allowed(memory, session)
    if not _ok:
        click.echo(_reason or "Realm not allowed by policy.", err=True)
        sys.exit(1)
    session.add(memory)
    session.flush()

    decision = Decision(
        memory_id=memory.id,
        chosen=chosen,
        alternatives=alt_list,
        criteria=[],
    )
    session.add(decision)

    if project:
        _link_memory_to_project(session, memory, project)

    replaced = {"replaced": [], "not_replaced": []}
    if replaces and not staged:
        from memee.engine.supersede import mark_from_ids

        replaced = mark_from_ids(session, memory, replaces, actor="cli")
    from memee.storage.audit import ACTION_RECORD, log_event

    log_event(session, ACTION_RECORD, memory)
    session.commit()
    stage_tag = " [staged]" if staged else ""
    click.echo(f"Decision recorded{stage_tag}: {chosen} (over {alternatives})")
    click.echo(f"  ID: {memory.id[:8]}...")
    for old in replaced["replaced"]:
        click.echo(f"  Replaces: {old['title']}")
    for ref in replaced["not_replaced"]:
        click.echo(f"  Not found, nothing replaced: {ref}", err=True)
    if replaces and staged:
        click.echo("  A staged decision replaces nothing until it is committed; "
                   "run `memee supersede` then.", err=True)


# ── Warn (Anti-Pattern) ──


@cli.command()
@click.argument("title")
@click.option(
    "--severity", "-s",
    type=click.Choice(["low", "medium", "high", "critical"]),
    default="medium",
)
@click.option("--trigger", required=True, help="When does this problem occur?")
@click.option("--consequence", required=True, help="What goes wrong?")
@click.option("--alternative", "-a", default="", help="What to do instead")
@click.option("--tags", "-t", default="", help="Comma-separated tags")
@click.option("--project", "-p", default="", help="Project path")
@click.option(
    "--stage", "staged", is_flag=True,
    help="Record into the staging pen (see `memee stage --help`).",
)
def warn(title, severity, trigger, consequence, alternative, tags, project, staged):
    """Record an anti-pattern: what NOT to do."""
    from memee.provenance import stamp
    from memee.storage.database import get_session, init_db
    from memee.storage.models import AntiPattern, Memory, MemoryType
    from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED

    engine = init_db()
    session = get_session(engine)

    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []

    memory = Memory(
        type=MemoryType.ANTI_PATTERN.value,
        title=title,
        content=f"Trigger: {trigger}\nConsequence: {consequence}\nAlternative: {alternative}",
        tags=tag_list,
        status=STATUS_STAGED if staged else STATUS_ACTIVE,
    )
    stamp(memory)
    from memee import plugins as _plugins
    _plugins.classify_memory(memory)
    _ok, _reason = _plugins.check_write_allowed(memory, session)
    if not _ok:
        click.echo(_reason or "Realm not allowed by policy.", err=True)
        sys.exit(1)
    session.add(memory)
    session.flush()

    ap = AntiPattern(
        memory_id=memory.id,
        severity=severity,
        trigger=trigger,
        consequence=consequence,
        alternative=alternative,
    )
    session.add(ap)
    if project:
        _link_memory_to_project(session, memory, project)
    from memee.storage.audit import ACTION_RECORD, log_event

    log_event(session, ACTION_RECORD, memory)
    session.commit()

    icon = {"low": "~", "medium": "!", "high": "!!", "critical": "!!!"}
    stage_tag = " [staged]" if staged else ""
    click.echo(f"Anti-pattern [{icon.get(severity, '!')}] {title}{stage_tag}")
    click.echo(f"  Trigger: {trigger}")
    click.echo(f"  Consequence: {consequence}")
    if alternative:
        click.echo(f"  Alternative: {alternative}")
    click.echo(f"  ID: {memory.id[:8]}...")


# ── Check ──


@cli.command()
@click.argument("context")
@click.option("--tags", "-t", default="", help="Comma-separated tags")
def check(context, tags):
    """Check context against known anti-patterns."""
    from memee.engine.search import search_anti_patterns
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None

    results = search_anti_patterns(session, context, tags=tag_list)

    if not results:
        click.echo("No matching anti-patterns found. You're clear.")
        return

    click.echo(f"WARNING: {len(results)} anti-pattern(s) match your context:")
    for i, r in enumerate(results, 1):
        m = r["memory"]
        ap = m.anti_pattern
        if ap:
            sev = ap.severity.upper()
            click.echo(f"  {i}. [{sev}] {m.title}")
            click.echo(f"     Trigger: {ap.trigger}")
            click.echo(f"     Consequence: {ap.consequence}")
            if ap.alternative:
                click.echo(f"     Do instead: {ap.alternative}")
        else:
            click.echo(f"  {i}. {m.title}")


# ── Validate ──


@cli.command()
@click.argument("memory_id")
@click.option("--evidence", "-e", default="", help="Evidence that it worked")
@click.option("--project", "-p", default="", help="Project path")
def validate(memory_id, evidence, project):
    """Validate a memory — confirm it worked in this context."""
    from memee.engine.confidence import update_confidence
    from memee.storage.database import get_session, init_db
    from memee.storage.models import MemoryValidation

    engine = init_db()
    session = get_session(engine)

    # Support partial ID matching
    memory = _find_memory(session, memory_id)
    if not memory:
        click.echo(f"Memory not found: {memory_id}")
        return

    project_id = None
    if project:
        proj = _get_project_by_path(session, project)
        if proj is None:
            raise click.ClickException(
                f"Project not registered: {project}. "
                "Run `memee project add <path>` first."
            )
        project_id = proj.id

    validation = MemoryValidation(
        memory_id=memory.id,
        project_id=project_id,
        validated=True,
        evidence=evidence,
        # The personal ladder's canon rung counts this as a human
        # confirmation (engine/personal_ladder.py).
        context={"human": True},
    )
    session.add(validation)

    old_maturity = memory.maturity
    new_score = update_confidence(memory, validated=True, project_id=project_id)

    from memee.storage.audit import ACTION_VALIDATE, log_event
    log_event(session, ACTION_VALIDATE, memory)

    session.commit()

    click.echo(f"Validated: {memory.title}")
    click.echo(f"  Confidence: {new_score:.0%} | Maturity: {old_maturity} -> {memory.maturity}")


# ── Status ──


@cli.command()
@click.option("--since", default="30d",
              help="Window, e.g. 7d / 30d / 12w (default 30d).")
@click.option("--layers", is_flag=True,
              help="Per briefing layer: bullets shown vs proven use vs "
                   "blanket credit, distinct memories and token cost.")
def adoption(since, layers):
    """Per-agent adoption: is each agent actually USING the memory?

    Reads (searches) and their acceptance rate come from search telemetry;
    writes (records) from the audit trail — both attributed to the agent that
    issued them. The number that matters for a cross-agent memory: not how much
    is stored, but how much each agent reads and contributes.

    "proven" counts evidence of use (a citation, a grounded lookup, an explicit
    validate, an accepted search); "credited" is the outcome loop's blanket
    credit for whatever the briefing showed before work that went well, and is
    reported separately because it proves nothing about use. Rows signed by
    ``import:*`` actors count toward neither."""
    import re as _re
    from datetime import timedelta

    from sqlalchemy import func

    from memee.storage.database import get_session, init_db
    from memee.storage.models import AuditEvent, SearchEvent, utcnow

    m = _re.match(r"(\d+)\s*([dhw])", (since or "30d").strip().lower())
    n, unit = (int(m.group(1)), m.group(2)) if m else (30, "d")
    delta = {"h": timedelta(hours=n), "d": timedelta(days=n),
             "w": timedelta(weeks=n)}[unit]
    cutoff = utcnow() - delta

    session = get_session(init_db())
    try:
        if layers:
            _echo_layer_usage(session, cutoff, f"{n}{unit}")
            return
        from memee.engine.telemetry import BRIEFING_MARKER

        # Reads per agent, briefings split from ranked searches. Aggregated in
        # Python — the row count here is tiny (one per event in the window).
        reads: dict[str, dict] = {}
        for agent, ranker, accepted_id in session.query(
            SearchEvent.actor_agent,
            SearchEvent.ranker_version,
            SearchEvent.accepted_memory_id,
        ).filter(SearchEvent.created_at >= cutoff).all():
            r = reads.setdefault(
                agent or "unknown", {"searches": 0, "accepted": 0, "briefs": 0})
            if ranker == BRIEFING_MARKER:
                r["briefs"] += 1
            else:
                r["searches"] += 1
                if accepted_id:
                    r["accepted"] += 1

        # Writes (records) per agent from the audit trail.
        writes: dict[str, int] = {}
        wrows = session.query(
            AuditEvent.actor_agent, func.count(AuditEvent.id)
        ).filter(
            AuditEvent.ts >= cutoff, AuditEvent.action == "record"
        ).group_by(AuditEvent.actor_agent).all()
        for agent, cnt in wrows:
            writes[agent or "unknown"] = int(cnt or 0)

        # Distinct projects those records are linked to. "190 records ·
        # 0 projects" is the signature of a client that never passes a
        # project — every one of its writes leaks into every briefing.
        from memee.storage.models import ProjectMemory

        projects: dict[str, int] = {}
        prows = session.query(
            AuditEvent.actor_agent,
            func.count(func.distinct(ProjectMemory.project_id)),
        ).join(
            ProjectMemory, ProjectMemory.memory_id == AuditEvent.memory_id
        ).filter(
            AuditEvent.ts >= cutoff, AuditEvent.action == "record"
        ).group_by(AuditEvent.actor_agent).all()
        for agent, cnt in prows:
            projects[agent or "unknown"] = int(cnt or 0)

        from memee.engine.layer_stats import proven_by_agent, usage_totals

        proven = proven_by_agent(session, cutoff)
        agents = sorted(set(reads) | set(writes) | set(proven))
        click.echo(f"=== MEMEE ADOPTION (last {n}{unit}) ===\n")
        if not agents:
            click.echo("No agent activity in this window yet.")
            click.echo("Tip: agents use the memory when told to — `memee doctor` "
                       "installs the standing instructions that make them.")
            return
        click.echo(f"  {'agent':<22} {'briefs':>6} {'reads':>6} {'used':>6} "
                   f"{'accept':>7} {'proven':>6} {'records':>8} {'projects':>8}")
        click.echo(f"  {'-'*22} {'-'*6} {'-'*6} {'-'*6} {'-'*7} {'-'*6} "
                   f"{'-'*8} {'-'*8}")
        for agent in agents:
            r = reads.get(agent, {})
            s = r.get("searches", 0)
            a = r.get("accepted", 0)
            rate = f"{(100*a/s):.0f}%" if s else "—"
            click.echo(f"  {agent[:22]:<22} {r.get('briefs', 0):>6} {s:>6} {a:>6} "
                       f"{rate:>7} {proven.get(agent, 0):>6} "
                       f"{writes.get(agent, 0):>8} "
                       f"{projects.get(agent, 0):>8}")
        # A blunt adoption signal: reads with zero acceptance = surfaced but
        # never used → the memory (or the routing) isn't earning its keep.
        total_s = sum(r["searches"] for r in reads.values())
        total_a = sum(r["accepted"] for r in reads.values())
        if total_s:
            click.echo(f"\n  Overall acceptance: {100*total_a/total_s:.0f}% "
                       f"({total_a}/{total_s} reads used).")
        _echo_usage_split(usage_totals(session, cutoff))
    finally:
        session.close()


_LAYER_NAMES = {
    "L0": "critical anti-patterns",
    "L0.5": "pinned policies",
    "L0.6": "open contexts",
    "L0.65": "staging backlog line",
    "L0.7": "canon re-check",
    "L0.8": "conscience",
    "L1": "task-routed",
    "L1w": "routed warnings",
}


def _echo_usage_split(t: dict) -> None:
    """Proven use vs blanket credit: two numbers, never summed."""
    from memee.storage.audit import (
        ACTION_USAGE_GROUNDED,
        ACTION_USAGE_JUDGED,
        ACTION_VALIDATE_CITED,
        ACTION_VALIDATE_IMPLICIT,
    )

    k = t["by_kind"]
    if t["proven"] or t["credited"] or t["ignored_import"]:
        click.echo("")
    if t["proven"]:
        click.echo(
            f"  Proven use: {t['proven']} (cited {k['cited']} · grounded "
            f"{k['grounded']} · judged {k.get('judged', 0)} · explicit "
            f"validate {k['explicit']} · accepted {k['accepted']}; "
            f"memee audit --action {ACTION_VALIDATE_CITED} / "
            f"{ACTION_USAGE_GROUNDED} / {ACTION_USAGE_JUDGED})")
    if t["credited"]:
        # The outcome loop: the briefing showed a memory, the task went well.
        # It moves application_count, so it answers "is canon forming from
        # work?", but it is not evidence the memory was used.
        click.echo(
            f"  Credited (blanket outcome credit, not proof of use): "
            f"{t['credited']} (memee audit --action {ACTION_VALIDATE_IMPLICIT})")
    if t["ignored_import"]:
        click.echo(f"  Ignored: {t['ignored_import']} usage rows signed by "
                   "import:* actors.")


def _echo_layer_usage(session, cutoff, label: str) -> None:
    """``memee adoption --layers``: which briefing layer earns its tokens."""
    from memee.engine.layer_stats import layer_usage, usage_totals

    data = layer_usage(session, cutoff)
    click.echo(f"=== MEMEE BRIEFING LAYERS (last {label}) ===\n")
    if not data["layers"]:
        click.echo("No briefings recorded in this window yet.")
        return
    click.echo(f"  {'layer':<7} {'what':<22} {'shown':>7} {'distinct':>8} "
               f"{'proven':>6} {'use%':>6} {'credited':>8} {'~tokens':>8}")
    click.echo(f"  {'-'*7} {'-'*22} {'-'*7} {'-'*8} {'-'*6} {'-'*6} "
               f"{'-'*8} {'-'*8}")
    for layer, d in data["layers"].items():
        rate = f"{100 * d['proven'] / d['shown']:.0f}%" if d["shown"] else "-"
        tok = d["tokens"] if d["tokens"] else "-"
        click.echo(
            f"  {layer:<7} {_LAYER_NAMES.get(layer, '')[:22]:<22} "
            f"{d['shown']:>7} {d['distinct']:>8} {d['proven']:>6} {rate:>6} "
            f"{d['credited']:>8} {tok:>8}"
        )
    click.echo(f"\n  {data['briefs']} briefings in window"
               + (f"; {data['legacy_briefs']} predate the layer ledger and "
                  "contribute routed (L1) bullets only." if data["legacy_briefs"] else "."))
    click.echo("  proven   = used later in the same session: cited [mem:…], "
               "looked up then referred\n"
               "             back to, explicit validate, or accepted search. "
               "use% = proven / shown.\n"
               "  credited = only the outcome loop's blanket credit (shown "
               "before work that went well).\n"
               "  import:* actors count toward neither. Always-on layers (L0, "
               "L0.5, L0.6) are never\n"
               "  outcome-credited by design: their numbers are a floor.")
    _echo_usage_split(usage_totals(session, cutoff))


@cli.command()
def status():
    """Show organizational learning summary."""
    from sqlalchemy import func

    from memee.storage.database import get_session, init_db
    from memee.storage.models import Memory, Organization, Project

    engine = init_db()
    session = get_session(engine)

    total = session.query(func.count(Memory.id)).scalar() or 0
    if total == 0:
        click.echo("Memee is empty. Start recording memories with 'memee record'.")
        return

    # Maturity distribution
    maturity_counts = dict(
        session.query(Memory.maturity, func.count(Memory.id))
        .group_by(Memory.maturity)
        .all()
    )

    # Type distribution
    type_counts = dict(
        session.query(Memory.type, func.count(Memory.id))
        .group_by(Memory.type)
        .all()
    )

    avg_confidence = session.query(func.avg(Memory.confidence_score)).scalar() or 0
    project_count = session.query(func.count(Project.id)).scalar() or 0
    org_count = session.query(func.count(Organization.id)).scalar() or 0

    click.echo("=== MEMEE LEARNING DASHBOARD ===")
    click.echo(f"Organizations: {org_count} | Projects: {project_count}")
    click.echo(f"Total memories: {total} | Avg confidence: {avg_confidence:.0%}")
    click.echo()

    click.echo("Maturity:")
    for level in ["canon", "validated", "tested", "hypothesis", "deprecated"]:
        count = maturity_counts.get(level, 0)
        bar = "#" * min(count, 40)
        click.echo(f"  {level:12s} {count:4d} {bar}")

    click.echo()
    click.echo("Types:")
    for t, count in sorted(type_counts.items(), key=lambda x: -x[1]):
        click.echo(f"  {t:15s} {count:4d}")

    # Staged drafts are invisible to every other surface, so say they exist.
    try:
        from memee.engine.stage_auto import staged_backlog

        backlog = staged_backlog(session)
        if backlog["count"]:
            click.echo()
            oldest = ""
            if backlog["oldest"] is not None:
                from datetime import datetime as _dt, timezone as _tz

                moment = backlog["oldest"]
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=_tz.utc)
                oldest = f", oldest {(_dt.now(_tz.utc) - moment).days}d"
            click.echo(
                f"Staging: {backlog['count']} lesson"
                f"{'' if backlog['count'] == 1 else 's'} waiting{oldest} "
                "— `memee stage list` / `memee stage auto`"
            )
    except Exception:
        pass


# ── Pulse — retrospective drill-down (v2.2.0, M4) ──
#
# ``memee status`` is synchronic (totals, maturity histogram), ``memee why``
# is targeted (single-snippet → canon hit). ``memee pulse`` answers the
# diachronic question receipts in the agent transcript invite: "what did
# Memee actually do recently?". Each bullet ends with a ``[mem:xxxxxxxx]``
# token so a follow-up ``memee cite <hash>`` is one keystroke away.


@cli.command()
@click.option(
    "--days", "-d", default=7, type=int,
    help="Lookback window in days (default: 7).",
)
@click.option(
    "--format", "fmt",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Output format. JSON is for tooling; text is the screenshotable view.",
)
def pulse(days, fmt):
    """Retrospective: what Memee actually did recently.

    Complements ``memee status`` (synchronic dashboard) and ``memee why``
    (single-snippet drill-down). Prints top reuses, prevented mistakes,
    fresh canon, hypotheses needing review, and a small ROI footer —
    each bullet ending with a ``[mem:xxxxxxxx]`` cite token.
    """
    import json as _json

    from memee.pulse import compute_pulse, format_pulse
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)
    try:
        payload = compute_pulse(session, days=days)
    finally:
        session.close()

    if fmt == "json":
        click.echo(_json.dumps(payload, indent=2))
        return

    click.echo(format_pulse(payload))


# ── Research Commands — REMOVED in v2.0.0 ──
# The autoresearch engine (create/log/run/status/meta/complete) was an
# orthogonal Karpathy-style harness, not institutional memory. It bloated
# every agent's MCP tool list and shipped a ~1.4 KLOC schema for nobody.
# Use a dedicated tool (e.g. wandb, optuna) for experiment tracking.


# ── LTR / hard-negative mining commands ──


@cli.group()
def ranker():
    """LTR ranker management (R9 #3 + #4)."""
    pass


@ranker.command("status")
def ranker_status():
    """Show registered LTR models and their status."""
    from memee.storage.database import get_session, init_db
    from memee.storage.models import LTRModel, SearchEvent
    from sqlalchemy import func

    engine = init_db()
    session = get_session(engine)
    rows = session.query(LTRModel).order_by(LTRModel.created_at.desc()).all()
    if not rows:
        click.echo("No LTR models registered.")
    else:
        for r in rows:
            click.echo(
                f"  {r.id[:8]}  {r.version:<20} {r.status:<11} "
                f"nDCG@10={r.eval_ndcg_at_10}  events={r.training_event_count}"
            )
    total_events = session.query(func.count(SearchEvent.id)).scalar() or 0
    accepted = (
        session.query(func.count(SearchEvent.id))
        .filter(SearchEvent.accepted_memory_id.isnot(None))
        .scalar()
        or 0
    )
    click.echo(f"\nSearchEvent total: {total_events}, accepted: {accepted}")
    click.echo("  (≥500 accepted recommended before training)")


@ranker.command("train")
@click.option("--version", "-v", required=True, help="Model version label (e.g. ltr_v1)")
@click.option(
    "--output-dir",
    "-o",
    default=None,
    help="Directory for model file (default: ~/.memee/models)",
)
def ranker_train(version, output_dir):
    """Train an LTR ranker on the SearchEvent + snapshot history."""
    from memee.engine import ltr
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)
    out = Path(output_dir) if output_dir else Path.home() / ".memee" / "models"
    model_id = ltr.train_and_register(session, out, version=version)
    if model_id is None:
        click.echo(
            "Training skipped — install `memee[ltr]` and ensure ≥30 "
            "SearchEvent accepted rows."
        )
        return
    click.echo(f"Trained ranker {version} → id {model_id[:8]} (status: candidate)")
    click.echo("Promote with: memee ranker promote " + model_id[:8])


@ranker.command("promote")
@click.argument("model_id")
def ranker_promote(model_id):
    """Promote a candidate ranker to production."""
    from memee.engine import ltr
    from memee.storage.database import get_session, init_db
    from memee.storage.models import LTRModel

    engine = init_db()
    session = get_session(engine)
    target = session.get(LTRModel, model_id)
    if target is None:
        # try prefix lookup
        rows = (
            session.query(LTRModel)
            .filter(LTRModel.id.like(f"{model_id}%"))
            .all()
        )
        if len(rows) != 1:
            click.echo(f"No unique model matching '{model_id}'")
            return
        target = rows[0]
    if ltr.promote(session, target.id):
        click.echo(f"Promoted {target.version} ({target.id[:8]}) to production.")
    else:
        click.echo("Promotion failed.")


@ranker.command("mine-negatives")
@click.option("--since-days", "-d", default=None, type=int, help="Limit window (days)")
@click.option(
    "--output",
    "-o",
    default=None,
    help="JSONL output path (default: ~/.memee/hard_negatives.jsonl)",
)
def ranker_mine_negatives(since_days, output):
    """Mine (rejected_top, accepted_lower) pairs to JSONL for retraining."""
    from memee.engine.hard_negatives import export_hard_negatives_jsonl
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)
    out = (
        Path(output)
        if output
        else Path.home() / ".memee" / "hard_negatives.jsonl"
    )
    n = export_hard_negatives_jsonl(session, out, since_days=since_days)
    click.echo(f"Exported {n} pairs to {out}")


@ranker.command("rerank-status")
def ranker_rerank_status():
    """Show cross-encoder rerank state (R14): active model, top-K, cache."""
    from memee.engine.reranker import (
        CrossEncoderReranker,
        DEFAULT_RERANK_MODEL,
        DEFAULT_RERANK_TOP_K,
    )

    rr = CrossEncoderReranker()
    state = rr.cache_state()
    if not rr.is_enabled():
        click.echo(
            "Cross-encoder rerank: OFF\n"
            "  Set MEMEE_RERANK_MODEL to enable, e.g.:\n"
            f"    export MEMEE_RERANK_MODEL=ms-marco-MiniLM-L-6-v2\n"
            f"  Default model: {DEFAULT_RERANK_MODEL}\n"
            f"  Default top-K: {DEFAULT_RERANK_TOP_K}\n"
            "  Optional dep: pip install memee[rerank]"
        )
        if state["load_failed"]:
            click.echo("  (last load attempt failed — see logs)")
        return
    click.echo("Cross-encoder rerank: ON")
    click.echo(f"  Model:   {state['model_name']}")
    click.echo(f"  Top-K:   {state['top_k']}")
    if state["loaded"]:
        click.echo(f"  Cache:   loaded ({state['cached_model_name']})")
    else:
        click.echo("  Cache:   not yet loaded (first search will warm it)")
    if state["load_failed"]:
        click.echo("  Status:  load_failed (rerank disabled this run)")


# ── Project Commands ──


@cli.group()
def project():
    """Project management commands."""
    pass


@project.command("register")
@click.argument("path", default=".")
@click.option("--name", "-n", default=None, help="Project name (default: directory name)")
@click.option("--tags", "-t", default="", help="Comma-separated tags")
@click.option("--stack", "-s", default="", help="Comma-separated stack items")
@click.pass_context
def project_register(ctx, path, name, tags, stack):
    """Register a project directory."""
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Organization, Project

    engine = init_db()
    session = get_session(engine)

    abs_path = str(Path(path).resolve())
    proj_name = name or Path(abs_path).name
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
    stack_list = [s.strip() for s in stack.split(",") if s.strip()] if stack else []

    org = session.query(Organization).filter_by(name=ctx.obj["org"]).first()
    if not org:
        click.echo(f"Organization '{ctx.obj['org']}' not found. Run 'memee init' first.")
        return

    existing = (
        session.query(Project)
        .filter_by(organization_id=org.id, path=abs_path)
        .first()
    )
    if existing:
        click.echo(f"Project already registered: {proj_name} ({abs_path})")
        return

    proj = Project(
        organization_id=org.id,
        name=proj_name,
        path=abs_path,
        tags=tag_list,
        stack=stack_list,
    )
    session.add(proj)
    session.commit()
    click.echo(f"Registered project: {proj_name} ({abs_path})")


@project.command("list")
@click.pass_context
def project_list(ctx):
    """List registered projects."""
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Organization, Project

    engine = init_db()
    session = get_session(engine)

    org = session.query(Organization).filter_by(name=ctx.obj["org"]).first()
    if not org:
        click.echo("No organization found. Run 'memee init' first.")
        return

    projects = session.query(Project).filter_by(organization_id=org.id).all()
    if not projects:
        click.echo("No projects registered. Use 'memee project register <path>'.")
        return

    for p in projects:
        stack = ", ".join(p.stack) if p.stack else "-"
        click.echo(f"  {p.name:20s} {p.path}")
        click.echo(f"  {'':20s} Stack: {stack}")


@project.command("sync")
@click.argument("path", default=".")
def project_sync(path):
    """Sync CLAUDE.md from project into Memee memories."""
    from memee.sync.claudemd import sync_claudemd

    abs_path = str(Path(path).resolve())
    stats = sync_claudemd(abs_path)
    click.echo(f"Synced from {abs_path}/CLAUDE.md:")
    for key, count in stats.items():
        if count > 0:
            click.echo(f"  {key}: {count}")


# ── Propagate ──


@cli.command()
@click.option("--threshold", "-t", default=0.55, help="Min confidence to propagate")
@click.option("--max", "-m", "max_prop", default=500, help="Max propagations")
def propagate(threshold, max_prop):
    """Auto-propagate validated patterns to matching-stack projects."""
    from memee.engine.propagation import run_propagation_cycle
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)

    stats = run_propagation_cycle(session, threshold, max_propagations=max_prop)
    click.echo("Auto-Propagation complete:")
    click.echo(f"  Checked:    {stats['memories_checked']} memories")
    click.echo(f"  Propagated: {stats['memories_propagated']} memories")
    click.echo(f"  New links:  {stats['total_new_links']}")
    click.echo(f"  Projects:   {stats['projects_reached']} reached")


@cli.command("propagate-repair")
@click.option(
    "--apply", "apply_", is_flag=True, default=False,
    help="Actually remove the spurious links. Default is a dry-run report.",
)
def propagate_repair(apply_):
    """Remove project links created only by a shared bookkeeping tag.

    Before the bookkeeping-tag fix, ``propagate_memory`` treated import/
    decompose provenance tags (``import``, ``claude``, ``project:<name>``, …)
    as topical — any memory that happened to also carry "import" as a literal
    tag (e.g. a Godot "WAV import" lesson) got linked to every project the
    importer ever auto-created. This finds and, with ``--apply``, removes
    exactly those links: only the ones ``propagate_memory`` itself created
    (see ``engine.propagation.audit_propagated_links``), never a memory's own
    source-project link or an ``inherit_memories`` link.
    """
    from memee.engine.propagation import repair_propagated_links
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        stats = repair_propagated_links(session, dry_run=not apply_)
    finally:
        session.close()

    verb = "Would remove" if stats["dry_run"] else "Removed"
    click.echo(f"{verb} {stats['found']} spurious project link(s)"
               + ("" if stats["dry_run"] else f" ({stats['removed']} deleted)"))
    for link in stats["links"][:50]:
        click.echo(
            f"  [{link['project_name']}] ⨯ '{link['memory_title']}' "
            f"(was relevance={link['old_relevance_score']:.3f}, "
            f"shared raw tags={link['raw_tag_overlap']})"
        )
    if len(stats["links"]) > 50:
        click.echo(f"  … and {len(stats['links']) - 50} more")
    if stats["dry_run"] and stats["found"]:
        click.echo("\nRun with --apply to remove these links.")


# ── Dream ──


@cli.command()
@click.option(
    "--rebuild-contradictions",
    is_flag=True,
    default=False,
    help=(
        "Purge every existing contradicts edge before running the "
        "cycle, so the v2.4.8 cross-encoder semantic gate re-evaluates "
        "all pairs. Use once after upgrading from v2.4.7 or earlier "
        "to clean up the naive-heuristic false-positive flood."
    ),
)
def dream(rebuild_contradictions):
    """Run Dream Mode: nightly knowledge processing cycle."""
    import os

    from memee.engine.dream import run_dream_cycle
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)

    # Honour the env var alongside the flag — useful for cron / hooks.
    env_rebuild = os.environ.get("MEMEE_REBUILD_CONTRADICTIONS", "").strip().lower()
    rebuild = rebuild_contradictions or env_rebuild in {"1", "true", "yes", "on"}

    from memee.scheduling import note_dream_result

    try:
        stats = run_dream_cycle(session, rebuild_contradictions=rebuild)
    except Exception as exc:
        note_dream_result([f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"])
        raise
    note_dream_result(stats.get("errors") or [])
    click.echo("Dream Mode complete:")
    if rebuild:
        threshold = os.environ.get("MEMEE_CONTRADICTION_THRESHOLD", "0.55")
        click.echo(
            f"  Contradictions purged:   {stats.get('contradictions_purged', 0)} (rebuilt)"
        )
        click.echo(
            f"  Contradictions found:    {stats['contradictions_found']}  "
            f"(after semantic gate, threshold {threshold})"
        )
    else:
        click.echo(f"  Contradictions:  {stats['contradictions_found']}")
    click.echo(f"  Connections:     {stats['connections_created']} new")
    click.echo(f"  Well-connected:  {stats['well_connected']} (informational — no confidence change)")
    click.echo(f"  Promotions:      {stats['promotions_applied']}/{stats['promotions_proposed']}")
    click.echo(
        f"  Quality:         {stats.get('quality_rescored', 0)} rescored, "
        f"{stats.get('quality_flagged', 0)} flagged for review"
    )
    click.echo(
        f"  Usage decay:     {stats.get('usage_decayed', 0)} surfaced-but-ignored "
        f"nudged down"
    )
    click.echo(
        f"  Ineffective:     {stats.get('warnings_flagged_ineffective', 0)} "
        f"warnings violated often, never a mistake (demoted, flagged)"
    )

    if stats.get("meta_patterns"):
        click.echo("  Meta-patterns:")
        for mp in stats["meta_patterns"]:
            click.echo(f"    - {mp}")

    if stats.get("digest"):
        click.echo("  Digest:")
        for d in stats["digest"][:5]:
            click.echo(f"    - {d}")

    if stats.get("errors"):
        click.echo(f"  {len(stats['errors'])} step(s) failed, the rest ran:", err=True)
        for e in stats["errors"]:
            click.echo(f"    - {e}", err=True)
        raise SystemExit(1)


@cli.command()
@click.option("--commit", is_flag=True, default=False,
              help="Write the re-scores and review flags (default: dry-run preview).")
@click.option("--list-flagged", is_flag=True, default=False,
              help="After running, list the memories now flagged for review.")
def polish(commit, list_flagged):
    """Raise memory quality: honestly re-score every memory and flag the weak
    ones with ``needs-review`` (a low-information word-bag no longer hides
    behind its length). Dry-run by default; the same pass runs inside `dream`,
    so import and normal work both stay honest."""
    from memee.engine.dream import _refine_quality, NEEDS_REVIEW_TAG
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    stats = _refine_quality(session)
    if commit:
        session.commit()
        where = "written"
    else:
        session.rollback()
        where = "preview (run with --commit to write)"

    click.echo(f"Polish — {where}:")
    click.echo(f"  Re-scored:        {stats['rescored']}")
    click.echo(f"  Flagged for review: {stats['flagged']}")
    click.echo(f"  Cleared:          {stats['unflagged']}")
    for d in stats["digest"][:10]:
        click.echo(f"    - {d}")

    if list_flagged and commit:
        from memee.storage.models import Memory
        from memee.storage.staging import active_memories
        rows = active_memories(session.query(Memory)).all()
        flagged = [m for m in rows if NEEDS_REVIEW_TAG in (m.tags or [])]
        if flagged:
            click.echo(f"\n  {len(flagged)} flagged for review:")
            for m in sorted(flagged, key=lambda x: x.quality_score or 0)[:20]:
                click.echo(f"    [{(m.quality_score or 0):.1f}] {m.title}")


# ── Recalibrate ──


@cli.command()
@click.option("--apply", "apply_", is_flag=True, default=False,
              help="Write the recalibration (default: dry-run preview, nothing written).")
@click.option("--digest", "digest_limit", default=20, show_default=True,
              help="Max number of changed-row lines to print.")
def recalibrate(apply_, digest_limit):
    """One-shot repair: make confidence_score honest again.

    Recomputes every memory's confidence_score from its Beta posterior
    (alpha/(alpha+beta)) instead of whatever it happens to hold, and resets
    alpha/beta/confidence_score for zero-evidence rows whose prior was
    corrupted by a non-posterior write (the pre-v2.4.23 dream connectivity
    boost, which added straight onto confidence_score and got laundered
    into alpha/beta on the next evaluate — the alpha≈1.98/beta≈0.02,
    confidence≈0.99-with-zero-validations signature). Zero-evidence rows
    are reset to the honest source-type prior (0.5 * SOURCE_MULTIPLIERS,
    e.g. 0.3 for imports) documented in CLAUDE.md's Confidence Scoring
    section. Dry-run by default; every changed row gets an audit event
    (action=recalibrate) when applied.
    """
    from memee.engine.recalibrate import run_recalibration
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    result = run_recalibration(session, apply=apply_, digest_limit=digest_limit)

    where = "APPLIED" if apply_ else "preview (run with --apply to write)"
    click.echo(f"Recalibrate — {where}:")
    click.echo(f"  Total memories:        {result.total}")
    click.echo(f"  Priors reset:          {result.reset_priors} "
               f"(zero-evidence rows with a corrupted prior)")
    click.echo(f"  Confidence re-derived: {result.rederived} "
               f"(alpha/beta unchanged, confidence_score realigned to posterior)")
    click.echo(f"  Unchanged:             {result.unchanged}")
    click.echo(
        f"  Zero-evidence >= 0.95 confidence: "
        f"{result.zero_evidence_high_conf_before} before -> "
        f"{result.zero_evidence_high_conf_after} after"
    )

    click.echo("\n  Confidence histogram (before -> after):")
    for label in result.before_histogram:
        before_n = result.before_histogram.get(label, 0)
        after_n = result.after_histogram.get(label, 0)
        click.echo(f"    {label}: {before_n:>4} -> {after_n:>4}")

    if result.digest:
        click.echo(f"\n  Sample changes (up to {digest_limit}):")
        for d in result.digest:
            click.echo(f"    - {d}")


# ── Review ──


@cli.command()
@click.argument("diff_source", default="-")
def review(diff_source):
    """Review git diff against institutional memory.

    Pass a diff file path, or use - for stdin (pipe from git diff).
    """
    import sys

    from memee.engine.review import review_diff
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)

    if diff_source == "-":
        diff_text = sys.stdin.read()
    else:
        diff_text = Path(diff_source).read_text()

    result = review_diff(session, diff_text)

    if result["warnings"]:
        click.echo(f"WARNINGS ({len(result['warnings'])}):")
        for w in result["warnings"]:
            sev = w["severity"].upper()
            click.echo(f"  [{sev}] {w['title']}")
            if w.get("alternative"):
                click.echo(f"         Fix: {w['alternative']}")
            click.echo(f"         Matched: {', '.join(w['matched_keywords'])}")

    if result["confirmations"]:
        click.echo(f"\nGOOD PATTERNS ({len(result['confirmations'])}):")
        for c in result["confirmations"]:
            click.echo(f"  [OK] {c['title']} ({c['maturity']})")

    if result["suggestions"]:
        click.echo(f"\nSUGGESTIONS ({len(result['suggestions'])}):")
        for s in result["suggestions"]:
            click.echo(f"  -> {s['title']} (conf: {s['confidence']:.0%})")

    if not result["warnings"] and not result["confirmations"]:
        click.echo("No warnings or pattern matches found.")

    stats = result.get("stats", {})
    click.echo(f"\nScanned {stats.get('lines_scanned', 0)} lines, "
               f"extracted {stats.get('keywords_extracted', 0)} keywords")


# ── Serve (MCP) ──


@cli.command()
@click.option("--project", "-p", default=".", help="Project path")
@click.option("--task", "-t", default="", help="What you're about to do")
@click.option(
    "--budget", "-b", type=int, default=None,
    help="Max tokens for briefing (default: MEMEE_BRIEF_TOKEN_BUDGET, 1200)",
)
@click.option("--full", is_flag=True, help="Full briefing (no token limit)")
@click.option(
    "--format", "fmt",
    type=click.Choice(["default", "compact"]),
    default="default",
    help="Output format. 'compact' strips headers and emits 5-7 short bullet "
         "lines; designed for hook injection where every token counts.",
)
@click.option(
    "--fast", is_flag=True, envvar="MEMEE_BRIEF_FAST",
    help="Lexical-only routing: never loads the embedding model or the "
         "cross-encoder. What the hooks use — a per-prompt hook cannot "
         "afford a multi-second model load. Also MEMEE_BRIEF_FAST=1.",
)
def brief(project, task, budget, full, fmt, fast):
    """Smart briefing: only relevant knowledge, token-budgeted.

    Wraps the smart router (default) or the full briefing engine (``--full``).
    The hook layer calls this on SessionStart and UserPromptSubmit with
    ``--format compact --budget 200..300``; humans usually want the default.

    Honours ``MEMEE_QUIET=1`` (master kill switch, v2.2.1): when set we
    print nothing and exit cleanly. Hooks fire on every prompt regardless
    of whether the conversation has anything to do with the user's
    knowledge base; ``MEMEE_QUIET`` is the user's "not now" channel.
    """
    import os
    if os.environ.get("MEMEE_QUIET"):
        # Cross-context shield: stay silent. Hook output is empty so the
        # agent's context isn't contaminated with Memee directives in
        # conversations that have nothing to do with Memee.
        return

    # Who is reading? A harness hook (Claude Code pipes a JSON payload with
    # ``hook_event_name`` / ``session_id`` on stdin) is filed as
    # ``claude-code-hook`` -- for the briefing event AND for the Layer-1 search
    # events the router fires underneath it -- instead of the catch-all ``cli``.
    # A human at a terminal has no payload and stays ``cli``.
    # ``provenance`` is stdlib-only, so this costs nothing before the exit below.
    is_hook = False
    try:
        from memee.provenance import is_hook_payload

        is_hook = is_hook_payload(_read_hook_payload())
    except Exception:
        pass

    if is_hook:
        _arm_hook_deadline()

    if not task:
        # UserPromptSubmit: the prompt arrives on stdin, not in argv.
        routed = _hook_prompt_routed()
        # Chit-chat ("ok díky", "stav?") would route nothing: leave before
        # SQLAlchemy, the models and the DB are even imported. Only stdlib
        # (engine.brief_terms) has run so far. The L0.6 handoff pointers a
        # chit-chat prompt used to repeat stay on the SessionStart brief.
        if is_hook and not full:
            from memee.engine.brief_terms import hook_prompt_is_silent

            if hook_prompt_is_silent(routed):
                return
        task = _clean_hook_prompt(routed)
        if (
            is_hook and not full and not task.strip()
            and _read_hook_payload().get("hook_event_name") == "UserPromptSubmit"
        ):
            return  # machine traffic filed as a prompt, not a session start
    elif is_hook and not full:
        from memee.engine.brief_terms import hook_prompt_is_silent

        if hook_prompt_is_silent(task):
            return

    from memee.engine.router import default_token_budget
    from memee.storage.database import get_session, init_db, init_db_fast

    if budget is None:
        budget = default_token_budget()

    # One open per hook run, and no create_all/bootstrap when the schema
    # stamp says the DB is current (storage.database.init_db_fast).
    engine = init_db_fast() if is_hook else init_db()
    session = get_session(engine)
    abs_path = _brief_abs_path(project)
    from memee.team import sync_soon

    sync_soon()

    hook_session = ""
    try:
        from memee.provenance import (
            HOOK_AGENT,
            clear_ambient_actor,
            set_ambient_actor,
        )

        hook_session = _hook_session_id() if is_hook else ""
        if is_hook:
            _tok = set_ambient_actor(HOOK_AGENT, hook_session)
            click.get_current_context().call_on_close(
                lambda: clear_ambient_actor(_tok)
            )
    except Exception:
        pass

    try:
        if full:
            # Full briefing: no token budget, no prepends, no footer.
            # This is the human-facing path (`memee brief --full`); the
            # hook layer always uses compact format. v2.2.2 fixed F1: the
            # full branch's result was being overwritten by the smart
            # router output below. Return the full briefing immediately.
            from memee.engine.briefing import briefing
            result = briefing(
                session, abs_path,
                task_description=task,
                compact=(fmt == "compact"),
            )
            click.echo(result)
            return

        result = _render_brief(
            session, engine, abs_path, task, budget, fmt, fast,
            is_hook=is_hook, hook_session=hook_session,
        )
    except Exception as e:
        # A briefing failure must never break the agent's session. Hooks run
        # this command on every prompt; if a corrupt DB or a search error
        # bubbled out, every keystroke would error out. Log to stderr and
        # exit 0 so the harness moves on.
        click.echo(f"memee brief: {e}", err=True)
        return

    click.echo(result)
    _record_brief(
        session, task, result, abs_path,
        session_id=(hook_session or _hook_session_id()) or None,
    )


def _brief_abs_path(project: str) -> str:
    """The project path a brief routes against, resolved without requiring
    it to exist (a fresh git worktree the agent opens before any setup)."""
    try:
        return str(Path(project).resolve(strict=False))
    except OSError:
        return project


def _render_brief(
    session, engine, abs_path: str, task: str, budget: int, fmt: str,
    fast: bool, *, is_hook: bool, hook_session: str = "",
    hook_event: str | None = None, quiet_percent: int | None = None,
) -> str:
    """Render one (non-``--full``) briefing. No output, no bookkeeping.

    Shared by ``memee brief`` and the running server's local hook endpoint
    (:mod:`memee.hook_endpoint`), so a brief rendered in either process goes
    through the same prepends, router, session trims and compaction.
    ``hook_event`` is the payload's ``hook_event_name``; ``None`` reads it
    from stdin (the CLI path).
    """
    from memee.engine import brief_trim
    from memee.engine.router import _count_tokens, smart_briefing

    per_prompt = bool(is_hook and (task or "").strip())
    # The first prompt that finds something gets a task briefing; later ones a
    # line or two, or nothing in a quiet conversation (engine/brief_trim).
    opening = False
    if per_prompt and hook_session:
        opening = brief_trim.is_opening_prompt(session, hook_session)
        if not opening and brief_trim.is_quiet_session(
            hook_session, brief_trim.quiet_percent(quiet_percent)
        ):
            return ""
        opening = opening and brief_trim.opening_tokens() > 0
        if opening:
            budget = max(budget, brief_trim.opening_tokens())

    # Build prepends FIRST so the compact path can subtract their
    # tokens from the budget — otherwise the prepend chain pushes
    # the final output over the user's budget. v2.1.0 had this bug:
    # _to_compact trimmed to budget, then we appended digest +
    # session-summary + update notice, and the result exceeded
    # whatever the hook layer asked for. Now: prepends compete for
    # budget alongside the bullets, and (in compact mode) prepends
    # are pinned through the trim — bullets get popped first.
    prepends = _gather_prepends(project_path=abs_path, engine=engine)

    # Proactive notice (insights told once, "1 question waiting" once a
    # day) — SessionStart only, never a per-prompt brief. Takes one of the
    # two prepend slots; the receipt/digest line it displaces is the less
    # actionable of the two.
    notice = _session_start_notice(session, task, hook_event=hook_event)
    if notice:
        prepends = prepends[:1] + [notice]

    # What the user wants in this project: once, at session start. The persona
    # file no longer carries it.
    project_wants = ""
    if not per_prompt:
        try:
            from memee.engine.profile import project_block

            project_wants = project_block(session, abs_path)
        except Exception:
            project_wants = ""
    if fmt != "compact":
        result = smart_briefing(
            session, abs_path, task=task, token_budget=budget,
            use_vectors=not fast,
        )
        if prepends:
            # Default (non-compact) format: just stitch prepends onto the
            # routed briefing as before. Compact mode handles its own
            # pinning in _to_compact below.
            prefix = "\n\n".join(prepends)
            result = f"{prefix}\n\n{result}" if result else prefix
        return "\n\n".join(b for b in (project_wants, result) if b)

    # Compact is the hook format: render via smart_briefing then
    # post-trim to 5-7 short lines (no decoration, no footer noise)
    # and re-check the budget. The router already enforces the
    # budget; we just strip and tighten.
    raw = smart_briefing(
        session, abs_path, task=task, token_budget=budget,
        use_vectors=not fast, per_prompt=per_prompt,
        # A hook cannot wait for a model.
        select="rule" if opening else "off" if is_hook else "",
    )
    # Per-session trims (engine/brief_trim.py), hook-only: the always-on
    # context pointers / staging line once per session (plus one repeat
    # when they changed), then non-critical bullets this session already
    # received within the dedupe window.
    seen = set()
    if is_hook and hook_session:
        raw, _ = brief_trim.drop_once_per_session(
            raw, brief_trim.once_history(session, hook_session)
        )
        seen = brief_trim.seen_refs(session, hook_session)
        raw, _dropped = brief_trim.drop_repeated(raw, seen)
    compact = _to_compact(
        raw, budget=budget, count_tokens=_count_tokens,
        pinned_prefix=("\n\n".join(prepends) if prepends else ""),
        max_bullets=brief_trim.max_bullets(per_prompt=per_prompt, opening=opening),
        # The "inspect with memee cite" footer teaches a convention
        # once; repeating it on every prompt of a session that
        # already got it is pure overhead.
        with_footer=not seen,
    )
    return "\n\n".join(b for b in (project_wants, compact) if b)


def _record_brief(
    session, task: str, result: str, abs_path: str, *, session_id: str | None,
) -> None:
    """Bookkeeping after a brief was printed. Never raises.

    The briefing event (what was shown, under the ambient actor), the brief
    archive and the menubar state — identical for ``memee brief`` and the
    server's local hook endpoint, so adoption stats stay comparable.
    """
    # Record WHAT the briefing showed, so the Stop hook can learn from the
    # outcome (engine/outcome.py): a briefing is a read, and a read followed
    # by successful work is evidence the routed memories helped. Best-effort
    # and env-gated (MEMEE_TELEMETRY) inside the recorder; the briefing has
    # already been printed, so nothing here may raise.
    try:
        from memee.engine.telemetry import record_briefing_event

        # Stamp the conversation id. UserPromptSubmit / SessionStart get the
        # same ``{"session_id", "cwd", ...}`` payload on stdin that the Stop
        # hook does, and ``MEMEE_SESSION`` / ``CLAUDE_SESSION_ID`` override
        # it. Without an id the event is session-less, and the Stop that
        # follows can only match it by a time window — which is how one
        # conversation's briefing ended up credited to another's success.
        record_briefing_event(
            session, task or "", (result or "").count("[mem:"),
            briefing_text=result or "",
            session_id=session_id or None,
        )
    except Exception:
        pass

    # v2.4.1: persist the briefing to the archive
    # (~/.memee/briefs/<ts>.md) so the menubar miniapp's
    # "Open last brief" action shows real content and an operator can
    # `cat` recent briefings. Best-effort: failure is silent —
    # archiving is decorative.
    try:
        from memee.bar.briefs import write_brief

        write_brief(task=task, body=result or "", project=abs_path)
    except Exception:
        pass

    # v2.3.0: stamp the bar state file so the menubar miniapp (when
    # running) reflects the brief that just fired. Best-effort: any
    # failure here is silently swallowed inside `record_brief` — the
    # briefing already landed and the state stamp is decorative.
    try:
        from memee.bar.state import record_brief
        # Conservative tallies. Bullet/token counts are coarse — the
        # popover shows "what just happened" magnitude, not precise stats.
        bullets = sum(
            1 for line in (result or "").splitlines() if line.strip()
        )
        tokens = max(0, len(result or "") // 4)
        # Lightweight totals so the popover can show canon-size without
        # the miniapp opening its own SQLAlchemy session. Avoid an extra
        # query path here: reuse the open session.
        from memee.storage.models import (
            AntiPattern, MaturityLevel, Memory,
        )
        from sqlalchemy import func
        totals: dict[str, int] = {}
        try:
            totals["memories"] = (
                session.query(func.count(Memory.id)).scalar() or 0
            )
            totals["canon"] = (
                session.query(func.count(Memory.id))
                .filter(Memory.maturity == MaturityLevel.CANON.value)
                .scalar() or 0
            )
            totals["validated"] = (
                session.query(func.count(Memory.id))
                .filter(Memory.maturity == MaturityLevel.VALIDATED.value)
                .scalar() or 0
            )
            totals["critical_warnings"] = (
                session.query(func.count(Memory.id))
                .join(AntiPattern, AntiPattern.memory_id == Memory.id)
                .filter(
                    AntiPattern.severity == "critical",
                    Memory.maturity != MaturityLevel.DEPRECATED.value,
                ).scalar() or 0
            )
        except Exception:
            totals = {}

        # v2.4.4: 7-day rolling impact + update notice for the bar.
        # Both are best-effort — broken impact summary or PyPI fetch
        # failure must NEVER affect the brief output the agent saw.
        impact_summary: dict[str, int] = {}
        try:
            from datetime import datetime, timedelta, timezone
            from memee.engine.impact import get_impact_summary
            from memee.storage.models import (
                ImpactEvent, ProjectMemory,
            )
            full = get_impact_summary(session)
            # The whole-history aggregates over-report on long-running
            # DBs (5-year-old org saying "147 mistakes avoided" feels
            # wrong on a Tuesday). Roll forward 7 days for the bar.
            since = datetime.now(timezone.utc) - timedelta(days=7)
            recent_impacts = (
                session.query(func.count(ImpactEvent.id))
                .filter(ImpactEvent.recorded_at >= since)
                .scalar() or 0
            )
            recent_avoidances = (
                session.query(func.count(ProjectMemory.memory_id))
                .filter(ProjectMemory.applied.is_(True))
                .filter(ProjectMemory.outcome == "avoided")
                .filter(ProjectMemory.outcome_evidence_type.isnot(None))
                .filter(ProjectMemory.applied_at >= since)
                .scalar() or 0
            )
            impact_summary = {
                "mistakes_avoided": int(recent_avoidances),
                "patterns_applied": int(recent_impacts),
                # canon_growth_7d: count of canon-tier memories whose
                # last_validated_at is within the window. Approximates
                # "canon that matured this week".
                "canon_growth_7d": int(
                    session.query(func.count(Memory.id))
                    .filter(Memory.maturity == MaturityLevel.CANON.value)
                    .filter(Memory.last_validated_at >= since)
                    .scalar() or 0
                ),
                "totals_all_time": {
                    "mistakes_avoided": int(full.get("mistakes_avoided") or 0),
                    "time_saved_minutes": int(full.get("total_time_saved") or 0),
                },
            }
        except Exception:
            impact_summary = {}

        update_status: dict = {}
        try:
            from memee.update_check import check as _check_update
            us = _check_update()
            update_status = {
                "available": bool(us.available),
                "current": us.current or "",
                "latest": us.latest or "",
                "checked_at": us.checked_at.isoformat() if us.checked_at else "",
            }
        except Exception:
            update_status = {}

        record_brief(
            project=abs_path, task=task,
            bullets=bullets, tokens=tokens,
            totals=totals or None,
            impact=impact_summary or None,
            update=update_status or None,
        )
    except Exception:
        pass


def _gather_prepends(project_path: str | None = None, engine=None) -> list[str]:
    """Compute the receipt prepends in display order.

    The full chain (top-to-bottom): onboarding arc → weekly digest →
    aggregate session receipt → last-session summary → update notice.

    Each receipt is independently silent when it has nothing to say; each
    is wrapped in a try/except so a broken receipt cannot break the
    briefing. Returns the list of non-empty receipt strings in display
    order.

    Layering rationale:
    - **onboarding** (v2.2.0 M2) outranks everything — a new user with
      an empty DB wants the arc, not a digest about zero activity.
    - **weekly digest** (M3) gives last-week context.
    - **aggregate session receipt** (v2.2.0 M1) is the *current*
      session's footnote — older context flanks it on either side.
    - **last-session summary** speaks to the previous session.
    - **update notice** (housekeeping) lands last so it never crowds
      the actual receipt.

    M6 orchestration enforces a hard cap of 2 channels per SessionStart;
    the priority order matches the layering above.
    """
    out: list[str] = []
    try:
        from memee.onboarding import format_onboarding_notice

        onboarding = format_onboarding_notice(project_path=project_path)
        if onboarding:
            out.append(onboarding)
    except Exception:
        pass

    # M6 orchestration: when the onboarding arc is active, suppress the
    # digest. New users with ~empty DBs would otherwise see "0 applied,
    # 0 promoted" stacked under their stage-1 onboarding line — exactly
    # the noise CEO and UX expert wanted earned silence to prevent.
    onboarding_active = False
    try:
        from memee.onboarding import is_onboarding_active

        onboarding_active = is_onboarding_active(project_path=project_path)
    except Exception:
        pass

    if not onboarding_active:
        try:
            from memee.digest import format_digest_notice

            digest = format_digest_notice()
            if digest:
                out.append(digest)
        except Exception:
            pass

    # Aggregate session receipt (M1 / v2.2.0). Window: the last hour up
    # to now — the brief is mid-session, so "session so far" is the
    # natural framing. Wrapped in its own try/except for hook safety;
    # opens a private DB session so the prepend can't leak the engine's
    # own state into another receipt.
    try:
        from datetime import datetime, timedelta, timezone

        from memee.receipts import format_session_receipt
        from memee.storage.database import (
            get_session as _gs,
            init_db as _idb,
        )

        _now = datetime.now(timezone.utc)
        # ``brief`` passes the engine it already opened: a second init_db
        # per prompt was ~half the hook's bootstrap cost.
        _ledger_session = _gs(engine if engine is not None else _idb())
        try:
            line = format_session_receipt(
                _ledger_session,
                since=_now - timedelta(hours=1),
                until=_now,
            )
        finally:
            _ledger_session.close()
        if line:
            out.append(line)
    except Exception:
        pass

    try:
        from memee.session_ledger import format_session_summary

        summary = format_session_summary()
        if summary:
            out.append(summary)
    except Exception:
        pass

    try:
        from memee.update_check import check, format_notice

        notice = format_notice(check(), prefix="> ")
        if notice:
            out.append(notice)
    except Exception:
        pass

    # M6 orchestration: hard cap of 2 prepend channels per briefing.
    # Otherwise a fresh setup could land 5+ blocks of prelude before the
    # actual briefing body — exactly the receipt fatigue UX expert flagged
    # as the #1 risk. The list is already in priority order (top-most
    # most important), so we just truncate to 2. The citation footer is
    # appended later by the briefing engine and isn't subject to this
    # cap — it's load-bearing instruction, not optional receipt.
    return out[:2]


_BRIEF_FOOTER_RE = re.compile(r"\[(?:\d+ memories\b|~\d+ tokens\b).*\]$")


def _to_compact(
    raw: str, budget: int, count_tokens, *, pinned_prefix: str = "",
    max_bullets: int = 7, with_footer: bool = True,
) -> str:
    """Trim a smart-briefing into a compact 5-7 line bullet list.

    Drops the verbose footer (the ``[N memories — memee search ...]`` and
    the ``[~X tokens / Y budget]`` lines) and any blank separators so the
    result fits comfortably inside the agent's context. Bullet markers
    from the router (``⚠``, ``✓``, ``[SEV]``) survive — they're already
    short and signal severity at a glance.

    Citation footer (``---\\nMemee context above. Inspect any memory with
    `memee cite <id-prefix>`.``) is appended after trimming when bullets
    actually fired and ``MEMEE_QUIET`` / ``MEMEE_NO_FOOTER`` are unset.
    Without bullets the footer has nothing to point at and is suppressed.

    If the trimmed output still exceeds the budget, lines are dropped from
    the tail until it fits or only one line remains. The footer is
    appended last and dropped before bullets if even the footer would
    overrun the budget.
    """
    if not raw and not pinned_prefix:
        return ""
    from memee.engine.citations import get_citation_footer

    bullets: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # Skip footer lines and section headers — bullets only.
        # A warning can start and end with brackets too: "[HIGH] … [from Sam, team]".
        if _BRIEF_FOOTER_RE.match(stripped):
            continue
        if stripped.endswith(":") and not stripped.startswith(("⚠", "✓", "[")):
            continue
        bullets.append(stripped)
        if len(bullets) >= max_bullets:
            break

    # v2.2.1: footer is now optional — None when MEMEE_QUIET / MEMEE_NO_FOOTER
    # is set, or when no bullets fired. The footer's job is to point at the
    # context above; without bullets it has nothing to point at.
    footer = get_citation_footer() if with_footer else None
    if not bullets and not pinned_prefix:
        footer = None
    footer_tokens = count_tokens(footer) if footer else 0
    # Pinned receipts (digest / session-summary / update notice) burn
    # budget too. Subtract their token cost from the bullet budget so the
    # final output respects whatever the hook layer asked for. Receipts
    # are PINNED through the trim — bullets pop first, footer second,
    # receipts last (they're the load-bearing "Memee did something"
    # signal, the user came back to the conversation for them).
    prefix_tokens = count_tokens(pinned_prefix) if pinned_prefix else 0
    # If the caller passed a budget so small the footer alone would blow
    # it, drop the footer rather than the bullets (callers running at
    # budget≪footer aren't shipping to a session hook — they're tests or
    # ad-hoc trims).
    include_footer = footer is not None and (budget - prefix_tokens) >= footer_tokens
    bullet_budget = budget - prefix_tokens - (footer_tokens if include_footer else 0)
    if bullet_budget < 0:
        # Receipts alone overrun the budget — the user asked for something
        # tiny and we have a lot to say. Keep the receipts (they're the
        # signal), drop the bullets entirely. Footer pinned only if any
        # headroom remains after receipts.
        bullets = []
        include_footer = footer is not None and (budget - prefix_tokens) >= footer_tokens
    else:
        while bullets and count_tokens("\n".join(bullets)) > bullet_budget:
            if len(bullets) == 1 and not pinned_prefix:
                break
            bullets.pop()

    pieces: list[str] = []
    if pinned_prefix:
        pieces.append(pinned_prefix)
    pieces.extend(bullets)
    if include_footer:
        pieces.append(footer)
    return "\n\n".join(pieces) if pinned_prefix else "\n".join(pieces)


@cli.command()
@click.option("--project", "-p", default=".", help="Project path")
@click.option("--persona", is_flag=True,
              help="Also inject your persona (who you are, how you work) so a "
                   "fresh agent in this project starts out knowing you.")
def inject(project, persona):
    """Inject organizational knowledge into project's CLAUDE.md."""
    from memee.engine.briefing import inject_claudemd

    abs_path = str(Path(project).resolve())
    result = inject_claudemd(abs_path, include_persona=persona)
    click.echo(f"Knowledge injected into {result['path']}")
    click.echo(f"  Action: {result['action']}")
    click.echo(f"  Section: {result['section_lines']} lines")
    click.echo(f"  Total CLAUDE.md: {result['total_lines']} lines")


@cli.command()
@click.option("--days", "-d", default=7, help="Number of days to look back")
def changelog(days):
    """Show what the organization learned recently."""
    from memee.engine.changelog import format_changelog, generate_changelog
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    data = generate_changelog(session, days=days)
    click.echo(format_changelog(data))


def _insight_show(days: int, use_llm: bool | None) -> None:
    """Render the brief. The narrative is best-effort: when the local model is
    unreachable (or ``--no-llm`` / ``MEMEE_INSIGHT_LLM=0``), the bullets print
    exactly as they always did."""
    from memee.engine.insight import (
        format_insight,
        generate_insight,
        synthesize_insight,
    )
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        data = generate_insight(session, days=days)
        narrative = None
        if use_llm is not False:
            narrative = synthesize_insight(session, data)
        click.echo(format_insight(data, narrative=narrative))
        # The interview's ONLY passive surface, and it is opt-in: silent
        # unless MEMEE_INTERVIEW=1 (see engine/interview.insight_line).
        from memee.engine.interview import insight_line
        line = insight_line(session, days=days)
        if line:
            click.echo("")
            click.echo(line)
    finally:
        session.close()


@cli.group(invoke_without_command=True)
@click.option("--days", "-d", default=7, help="Window for recurring themes")
@click.option(
    "--llm/--no-llm", "use_llm", default=None,
    help="Ask the local model to connect the signals into a narrative "
         "(default: try, fall back silently; MEMEE_INSIGHT_LLM=0 disables)",
)
@click.pass_context
def insight(ctx, days, use_llm):
    """A proactive brief that thinks: contradictions, failing lessons, stale
    canon, recurring themes — each with a recommendation.

    With no subcommand it prints the brief. `ack` silences an item for good,
    `snooze` until a date.
    """
    if ctx.invoked_subcommand is not None:
        return
    _insight_show(days, use_llm)


@insight.command("show")
@click.option("--days", "-d", default=7, help="Window for recurring themes")
@click.option("--llm/--no-llm", "use_llm", default=None,
              help="Local-model narrative (default: try, fall back silently)")
def insight_show(days, use_llm):
    """Print the brief (what `memee insight` does with no arguments)."""
    _insight_show(days, use_llm)


@insight.command("ack")
@click.argument("token")
@click.option("--days", "-d", default=7, help="Window used to resolve the item")
def insight_ack(token, days):
    """Mark an item handled — it stops being surfaced.

    TOKEN is a memory hash (as printed in `[mem:abc12345]`), a theme's tag, or
    a full `section:ref` key. Acking an item backed by a memory also records
    that the memory was used.
    """
    from memee.engine.insight import ack
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        result = ack(session, token, days=days, agent="cli")
        if not result["keys"]:
            raise click.ClickException(
                f"Nothing in the current brief matches {token!r}. Use the "
                "[mem:…] hash, a theme tag, or the full section:ref key."
            )
        for key in result["keys"]:
            click.echo(f"✓ acked {key}")
        if result["impacts"]:
            click.echo(f"  (recorded {result['impacts']} impact event(s))")
    finally:
        session.close()


@insight.command("snooze")
@click.argument("token")
@click.option("--days", "-d", default=7, help="Hide it for this many days")
@click.option("--window", default=7, help="Window used to resolve the item")
def insight_snooze(token, days, window):
    """Hide an item until later — "not now", not "handled"."""
    from memee.engine.insight import snooze
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        result = snooze(session, token, days=days, window_days=window)
        if not result["keys"]:
            raise click.ClickException(
                f"Nothing in the current brief matches {token!r}."
            )
        until = result["until"].strftime("%Y-%m-%d")
        for key in result["keys"]:
            click.echo(f"💤 snoozed {key} until {until}")
    finally:
        session.close()


@insight.command("propose")
@click.option(
    "--tag", "tags", multiple=True,
    help="Draft for this theme tag (repeatable). Default: every recurring "
         "theme the brief found.",
)
@click.option("--days", "-d", default=7, help="Window for recurring themes")
@click.option("--max-rules", default=5, help="Maximum rules drafted per theme")
@click.option(
    "--llm/--no-llm", "use_llm", default=True,
    help="Ask the local model to draft the rules. There is no heuristic "
         "fallback: --no-llm (or MEMEE_CANON_DRAFT=0) drafts nothing.",
)
@click.option(
    "--dry-run", is_flag=True,
    help="Print the drafts without writing anything.",
)
def insight_propose(tags, days, max_rules, use_llm, dry_run):
    """Turn recurring themes into candidate canon — into the STAGING pen.

    The brief can say a tag came up 89 times; it cannot say what the rule is.
    This asks the local model to read those memories and propose the rules they
    imply. Nothing goes live: every accepted draft is staged, gated and
    audited, and waits for `memee stage commit`.
    """
    from memee.engine.canon_draft import format_proposal, propose_canon
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        data = propose_canon(
            session,
            days=days,
            tags=list(tags) or None,
            max_rules=max_rules,
            use_llm=use_llm,
            commit=not dry_run,
        )
        click.echo(format_proposal(data))
    finally:
        session.close()


@cli.command()
@click.option("--days", "-d", default=7, help="Window used to find a signal")
@click.option("--list", "list_state", is_flag=True,
              help="Show what has been asked, answered, skipped and snoozed")
@click.option("--yes", "yes_flag", is_flag=True,
              help='Answer "yes" to a `Still true: …?` question and exit')
@click.option("--no", "no_flag", is_flag=True,
              help='Answer "no" to a `Still true: …?` question and exit')
@click.option("--answer", "answer_text", default="",
              help="Answer the open question non-interactively")
@click.option("--skip", "skip_flag", is_flag=True,
              help="Never ask the open question again")
@click.option("--later", "later_flag", is_flag=True,
              help="Snooze the open question (see --snooze-days)")
@click.option("--snooze-days", default=None, type=int,
              help="How long `later` lasts (default 7)")
@click.option("--reset-skips", "reset_flag", is_flag=True,
              help="Clear every permanent skip in this brain (explicit only)")
def interview(days, list_state, yes_flag, no_flag, answer_text, skip_flag,
              later_flag, snooze_days, reset_flag):
    """Answer one short question — Memee interviews you (opt-in, 1×/day).

    Memee can mine what your agents say, but it cannot derive what only you
    know: which of two contradicting rules holds, what you decided about the
    thing you keep working on, whether an old rule is still true. So it asks —
    at most ONE question a day, only when a real signal backs it, and never
    from a hook or a briefing.

    Every question takes `skip` (never again), `later` / bare Enter (snooze),
    or an answer. `MEMEE_INTERVIEW=0` turns it off entirely; `MEMEE_QUIET=1`
    silences it with everything else.
    """
    from memee.engine import interview as iv
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        if iv.quiet():
            return                      # MEMEE_QUIET: silence means silence
        if not iv.enabled():
            click.echo(
                "The interview is off (MEMEE_INTERVIEW=0). Unset it to let "
                "Memee ask one question a day."
            )
            return

        if reset_flag:
            n = iv.reset_skips(session)
            click.echo(f"Cleared {n} skipped question(s) — they may be asked again.")
            return

        if list_state:
            state = iv.state_report(session)
            open_q = state["open"]
            click.echo(
                f"Asked today: {state['asked_today']}/{state['max_per_day']}"
            )
            if open_q:
                click.echo(f"Open: {open_q['question']}  [{open_q['key']}]")
            for item in state["snoozed"]:
                until = item["until"].strftime("%Y-%m-%d") if item["until"] else "?"
                click.echo(f"Snoozed until {until}: {item['key']}")
            for item in state.get("kept") or []:
                until = item["until"].strftime("%Y-%m-%d") if item["until"] else "?"
                click.echo(f"Kept until {until}: {item['key']}")
            if state["skipped"]:
                click.echo(f"Skipped ({len(state['skipped'])}): "
                           + ", ".join(state["skipped"][:5]))
            if state["answered"]:
                click.echo(f"Answered: {len(state['answered'])}")
            return

        # Dismissals act ONLY on a question already on the table. Minting one
        # just to skip it would burn the day's single slot on a question the
        # operator never saw — and "never ask this again" would silence
        # something they were never asked.
        if skip_flag or later_flag:
            open_q = iv.open_question(session)
            if not open_q:
                click.echo("No open question to skip.")
                return
            if skip_flag:
                iv.skip(session, open_q["key"])
                click.echo("Skipped — Memee will never ask that again.")
                return
            result = iv.snooze(session, open_q["key"],
                               days=snooze_days or iv.DEFAULT_SNOOZE_DAYS)
            click.echo(f"Later — asking again after "
                       f"{result['until'].strftime('%Y-%m-%d')}.")
            return

        question = iv.next_question(session, days=days)
        if not question:
            click.echo("Nothing worth asking today.")
            return

        # Non-interactive answers first — a flag is an explicit instruction and
        # must never also open a prompt.
        given = ""
        if yes_flag:
            given = "yes"
        elif no_flag:
            given = "no"
        elif answer_text.strip():
            given = answer_text.strip()

        if not given:
            click.echo(iv.format_question(question))
            try:
                given = input("  > ").strip()
            except (EOFError, KeyboardInterrupt):
                # Nobody is holding the keyboard (CI, a pipe, a Ctrl-C).
                # Print the question, take nothing, exit clean — the question
                # stays open for the next time somebody is actually there.
                click.echo("")
                return

        lowered = given.lower()
        if lowered in ("skip", "never"):
            iv.skip(session, question["key"])
            click.echo("Skipped — Memee will never ask that again.")
            return
        if not given or lowered in ("later", "l", "snooze", "not now"):
            result = iv.snooze(session, question["key"],
                               days=snooze_days or iv.DEFAULT_SNOOZE_DAYS)
            click.echo(f"Later — asking again after "
                       f"{result['until'].strftime('%Y-%m-%d')}.")
            return

        result = iv.answer(session, question["key"], given)
        status = result.get("status")
        if status in ("recorded", "merged"):
            click.echo(f"✓ Recorded as a decision: {result.get('title', '')}")
            click.echo(f"  [mem:{str(result.get('memory_id', ''))[:8]}]")
        elif status == "settled":
            click.echo(f"✓ “{result['winner']}” holds — "
                       f"“{result['loser']}” marked as losing ground.")
        elif status == "confirmed":
            click.echo("✓ Confirmed — confidence nudged up.")
        elif status == "invalidated":
            click.echo("✓ Noted as no longer true — confidence nudged down.")
        elif status == "forgotten":
            click.echo(f"✓ Forgotten — “{result.get('title', '')}” deprecated "
                       "(soft; the row is kept and the briefing stops "
                       "showing it).")
        elif status == "kept":
            until = result.get("until")
            when = until.strftime("%Y-%m-%d") if until else "later"
            click.echo(f"✓ Kept — Memee won't ask about it again before {when}.")
        elif status == "snoozed":
            click.echo(f"Later — asking again after "
                       f"{result['until'].strftime('%Y-%m-%d')}.")
        elif status == "rejected":
            click.echo("Not stored: " + "; ".join(result.get("issues", [])))
            click.echo("  The question stays open — answer it with a bit more "
                       "detail when you have a moment.")
        elif status == "ambiguous":
            options = " / ".join(result.get("options", []))
            click.echo(f"Didn't catch which one you meant ({options}). "
                       "The question stays open.")
        elif status == "gone":
            click.echo("That memory is gone — closing the question.")
        elif status == "unavailable":
            click.echo("That memory is not readable in this brain — nothing "
                       "was changed.")
        else:
            click.echo(f"Nothing recorded ({status}).")
    finally:
        session.close()


@cli.command("benchmark")
@click.option("--scenario", "-s", default=None, help="Run specific scenario only")
@click.option("--seed", default=42, help="Random seed for reproducibility")
def benchmark_cmd(scenario, seed):
    """Run OrgMemEval — organizational memory benchmark."""
    from memee.benchmarks.orgmemeval import format_report, run_orgmemeval

    scenarios = [scenario] if scenario else None
    click.echo("Running OrgMemEval benchmark...")
    results = run_orgmemeval(scenarios=scenarios, seed=seed)
    click.echo(format_report(results))


@cli.command()
@click.option(
    "--rebuild",
    is_flag=True,
    help="Re-embed EVERY memory. Required after changing the embedding model "
    "or dimension (MEMEE_EMBED_MODEL / MEMEE_EMBED_DIM) — vectors from "
    "different models/dims live in incompatible spaces and must not be mixed.",
)
def embed(rebuild):
    """Generate vector embeddings for memories (requires memee[vectors]).

    Default: embeds only memories that don't have an embedding yet.

    ``--rebuild``: regenerates embeddings for ALL memories with the currently
    configured model. Run this once after switching the embedding model or
    dimension (e.g. the v2.4 move from all-MiniLM-L6-v2/384 to
    Qwen3-Embedding-0.6B/256) — the old vectors are otherwise incompatible and
    hybrid search would mix spaces.
    """
    from memee.config import get_settings
    from memee.engine.embeddings import embed_memory_text
    from memee.engine.search import (
        _has_embeddings,
        _invalidate_embedding_cache,
        embed_all_memories,
    )
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Memory

    cfg = get_settings()
    engine = init_db()
    session = get_session(engine)

    if not rebuild:
        click.echo("Generating embeddings...")
        count = embed_all_memories(session)
        if count == 0:
            click.echo("No memories to embed (or embedding model unavailable).")
            click.echo("Install with: pip install memee[vectors]")
        else:
            click.echo(f"Embedded {count} memories. Hybrid search is now active.")
        return

    # ── --rebuild: re-embed every memory with the configured model ──
    if not _has_embeddings():
        click.echo("sentence-transformers not installed. Run: pip install memee[vectors]")
        return

    memories = session.query(Memory).all()
    total = len(memories)
    if total == 0:
        click.echo("No memories to embed.")
        return

    # Probe once so a model that can't load fails loud instead of silently
    # writing empty vectors over the whole store.
    if not embed_memory_text("probe title", "probe content", ["probe"]):
        click.echo(
            f"Embedding model '{cfg.embed_model}' could not be loaded — "
            "nothing rebuilt. Search stays BM25-only.\n"
            "Install with: pip install memee[vectors]"
        )
        return

    click.echo(
        f"Rebuilding embeddings for all {total} memories "
        f"with {cfg.embed_model} ({cfg.embed_dim}-dim)..."
    )
    count = 0
    with click.progressbar(memories, label="Embedding") as bar:
        for m in bar:
            m.embedding = embed_memory_text(
                m.title, m.content, m.tags, gloss=m.summary)
            count += 1
            if count % 100 == 0:
                session.flush()
    session.commit()
    _invalidate_embedding_cache()
    click.echo(
        f"Rebuilt embeddings for {count} memories "
        f"with {cfg.embed_model} ({cfg.embed_dim}-dim). Hybrid search is now active."
    )


@cli.command()
@click.option(
    "--judge", is_flag=True, default=False,
    help="Ask a local LLM (oMLX/Ornith — MEMEE_LLM_BASE_URL) to resolve the "
         "ambiguous cosine grey band (0.70-0.92 by default). Without this "
         "flag, grey-band pairs are only listed, not resolved.",
)
@click.option(
    "--apply", "apply_", is_flag=True, default=False,
    help="Actually merge judged duplicates. Default is a dry-run report. "
         "Has no effect without --judge.",
)
@click.option(
    "--max-pairs", "max_pairs", default=None, type=int,
    help="Cap how many grey-band pairs to ask the LLM about "
         "(env MEMEE_DEDUP_JUDGE_MAX_PAIRS, default 30).",
)
def dedupe(judge, apply_, max_pairs):
    """Find near-duplicate memories in the semantic grey band.

    The write-time check and the nightly dream pass only merge pairs at or
    above a high cosine-similarity threshold (0.92 by default) — safe, but
    it misses real duplicates that land lower, such as a paraphrase written
    in a different language. This command surfaces the ambiguous
    [0.70, 0.92) band between "clearly the same" and "clearly unrelated";
    with ``--judge`` it asks a local LLM to decide each pair, one call per
    pair, language-independent. Dry-run by default — pass ``--apply`` to
    actually merge. See ``memee dream`` for the fixed-threshold passes and
    ``MEMEE_DREAM_LLM=1`` to run this judge nightly instead of on demand.
    """
    from memee.engine.dedup_judge import find_grey_band_memory_pairs, run_memory_dedup_judge
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        if not judge:
            pairs = find_grey_band_memory_pairs(session, limit=max_pairs)
            click.echo(
                f"{len(pairs)} candidate pair(s) in the grey band "
                "(not resolved — pass --judge to ask a local LLM)."
            )
            for p in pairs:
                click.echo(f"  '{p['a'].title}' <-> '{p['b'].title}' (cos={p['cosine']:.3f})")
            return

        stats = run_memory_dedup_judge(session, apply=apply_, max_pairs=max_pairs)
        click.echo(
            f"{stats['candidates']} candidate pair(s), {stats['judged']} judged "
            f"({stats['same']} same / {stats['different']} different), "
            f"{stats['skipped_cached']} already cached."
        )
        if stats["endpoint_unreachable"]:
            click.echo(
                "LLM endpoint unreachable — grey-band pairs left unresolved this run."
            )
        verb = "Merged" if apply_ else "Would merge"
        for p in stats["pairs"]:
            status = p.get("skipped", verb)
            click.echo(f"  {status}: '{p['loser_title']}' -> '{p['winner_title']}' (cos={p['cosine']:.3f})")
        if not apply_ and stats["same"]:
            click.echo("\nRun with --apply to merge these.")
    finally:
        session.close()


@cli.command("reindex-tags")
def reindex_tags():
    """Rebuild the MemoryTag / ProjectTag index from JSON columns.

    Pre-v2.4.14 ``memee record``, MCP ``memory_record``, and ``pack install``
    saved ``Memory.tags`` JSON without populating the ``MemoryTag`` index.
    The router's pinned-policy "global" branch reads that index, so a row
    with tags but no MemoryTag entry leaked across stacks (a python-tagged
    pin showed up on react tasks). v2.4.14 fixes the write paths; run this
    once on an existing install to repair already-stored rows.
    """
    from memee.engine.tag_index import rebuild_all_tag_indexes
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)
    click.echo("Rebuilding tag indexes...")
    result = rebuild_all_tag_indexes(session)
    click.echo(
        f"Done. memory_tags: {result['memory_tags']} rows · "
        f"project_tags: {result['project_tags']} rows."
    )


@cli.command()
@click.option(
    "--auto", is_flag=True,
    help="Run in hook mode: infer project + diff from CWD, exit 0 on no-op, "
         "write nothing to stdout unless something was learned.",
)
@click.option(
    "--project", "-p", default="",
    help="Project path (default: current directory)",
)
@click.option(
    "--diff", "diff_text", default="",
    help="git diff text to review. Default: read from `git diff` in --project.",
)
@click.option(
    "--outcome", default="success",
    type=click.Choice(["success", "failure"]),
    help="Outcome of the task being reviewed.",
)
@click.option("--agent", default="", help="Agent / developer name")
@click.option("--model", default="", help="AI model used (claude-opus-4, gpt-4o, ...)")
@click.option(
    "--commit-message", "commit_message", default="",
    help="Commit message the diff belongs to. A fix/revert/regression "
         "message unlocks minting: hunks that matched no existing memory "
         "become lesson candidates (quality gate still decides).",
)
@click.option(
    "--transcript", "transcript_path", default="",
    help="Mine a Claude Code JSONL session transcript for lessons, "
         "corrections and an unfinished-work handoff instead of reviewing "
         "a diff.",
)
@click.option(
    "--transcript-stdin", is_flag=True,
    help="Hook mode for SessionEnd: read the hook payload JSON "
         '({"session_id", "transcript_path", "cwd"}) from stdin and mine '
         "that transcript. Always exits 0; errors go to ~/.memee/learn.log.",
)
@click.option(
    "--catch-up", "catch_up_mode", is_flag=True,
    help="Mine the Claude Code transcripts the SessionEnd hook never saw "
         "(closed window, Ctrl-C, crash, sleep). Oldest first, bounded by "
         "--max and --budget-seconds; a mined file is remembered in "
         "<db dir>/learn-registry.json. Always exits 0; nothing on stdout "
         "unless --dry-run; errors go to ~/.memee/learn.log.",
)
@click.option(
    "--max", "catch_up_max", default=5, show_default=True, type=int,
    help="--catch-up: mine at most this many transcripts per run.",
)
@click.option(
    "--budget-seconds", "catch_up_budget", default=8.0, show_default=True,
    type=float,
    help="--catch-up: stop starting new files once this much wall time is "
         "spent (it runs from a SessionStart hook).",
)
@click.option(
    "--since", "catch_up_since", default=None, type=float,
    help="Catch-up only: ignore transcripts older than this many days.",
)
@click.option(
    "--dry-run", is_flag=True,
    help="--catch-up: print the plan (file, age, turns, why skipped) and "
         "write nothing — no registry change, no DB rows. --drain: extract "
         "and print what WOULD be staged, write nothing (queue rows "
         "untouched too, so re-running costs nothing).",
)
@click.option(
    "--drain", "drain_mode", is_flag=True,
    help="Process the session-LLM extraction queue: condense each queued "
         "transcript (session id + path were enqueued cheaply by the "
         "SessionEnd hook), call the local LLM, and stage what survives "
         "the quality gate (`memee stage list` to review). This is the "
         "worker half of session write-back — run it by hand, from a "
         "LaunchAgent/cron, or a dream pass. NOT a hook itself: it may "
         "block on a slow/unreachable local endpoint, so never wire it "
         "into SessionEnd.",
)
@click.option(
    "--drain-limit", default=5, show_default=True, type=int,
    help="--drain: process at most this many queued sessions per run.",
)
@click.option(
    "--drain-session", "drain_session", default="",
    help="--drain: process only this one session id (useful for retrying "
         "a specific failed row).",
)
@click.option(
    "--until-empty", "drain_until_empty", is_flag=True,
    help="--drain: keep taking batches until no queued session is due or "
         "--max-seconds is spent (ignores --drain-limit). Probes the "
         "endpoint first and exits 0 at once when it is down — the mode for "
         "a LaunchAgent that runs every ~30 minutes.",
)
@click.option(
    "--max-seconds", "drain_max_seconds", default=None, type=float,
    help="--drain: wall-time budget; no new session is started past it "
         "(default 1500 with --until-empty, unlimited otherwise).",
)
@click.option(
    "--concurrency", "drain_concurrency", default=None, type=int,
    help="--drain: parallel LLM calls (default MEMEE_SESSION_LLM_MAX_CONCURRENT, 4).",
)
@click.option(
    "--json", "as_json", is_flag=True,
    help="Print the full structured review payload as JSON instead of the "
         "one-line English sentence. Useful for scripts and for debugging "
         "the Stop hook receipt.",
)
def learn(
    auto, project, diff_text, outcome, agent, model, commit_message,
    transcript_path, transcript_stdin, catch_up_mode, catch_up_max,
    catch_up_budget, catch_up_since, dry_run, drain_mode, drain_limit,
    drain_session, drain_until_empty, drain_max_seconds, drain_concurrency,
    as_json,
):
    """Post-task review: scan the latest diff, validate patterns, log impact.

    The Stop hook fires this with ``--auto`` so the loop closes without the
    agent having to remember. In auto mode:

      * The current directory is treated as the project.
      * ``git diff`` (working tree) is captured and fed to the review engine.
      * On a no-op (empty diff, no recent activity), exit 0 silently.
      * On a successful review, print exactly one structured line.
      * Any error goes to stderr and we still exit 0 — a hook MUST NOT
        fail the agent's session.

    Manual mode (without ``--auto``) is for humans / scripts that want to
    explicitly drive the review against a chosen diff.

    Honours ``MEMEE_QUIET=1`` in --auto mode: prints nothing, exits 0.
    The Stop hook fires regardless of whether the conversation involved
    Memee at all; ``MEMEE_QUIET`` is the cross-context shield.
    """
    import os as _os
    import subprocess as _sub

    if auto and _os.environ.get("MEMEE_QUIET"):
        return

    # ── Session-LLM worker: drain the extraction queue ──
    #
    # Deliberately its own branch, checked before catch-up/transcript: this
    # is never a hook (it may block on a network call to a local model), so
    # it has no --auto/--transcript-stdin entanglement to worry about.
    if drain_mode:
        _run_session_llm_drain(
            limit=drain_limit,
            session_filter=drain_session,
            dry_run=dry_run,
            agent=agent,
            as_json=as_json,
            until_empty=drain_until_empty,
            max_seconds=drain_max_seconds,
            concurrency=drain_concurrency,
        )
        return

    # ── Catch-up: the transcripts SessionEnd never saw ──
    #
    # SessionEnd fires only on a clean exit; on the real machine 57 of 61
    # transcripts in eight days were never mined. The second SessionStart
    # hook runs this, so it must be bounded (--max / --budget-seconds) and
    # silent on stdout — Claude Code renders hook stdout into the agent's
    # context.
    if catch_up_mode:
        _run_catch_up(
            max_files=catch_up_max,
            budget_seconds=catch_up_budget,
            since_days=catch_up_since,
            dry_run=dry_run,
            agent=agent,
            as_json=as_json,
        )
        return

    # ── Session write-back (plan 2.1) ──
    #
    # A transcript run is a different job from a diff review: it mines the
    # conversation, not the code, so it short-circuits the rest of this
    # command. Both entry points land here — the explicit ``--transcript``
    # a human types, and ``--transcript-stdin``, which is what the
    # SessionEnd hook fires.
    if transcript_path or transcript_stdin:
        _run_transcript_learn(
            transcript_path=transcript_path,
            from_stdin=transcript_stdin,
            project=project,
            agent=agent,
            as_json=as_json,
        )
        return

    # ── Which conversation is this? ──
    #
    # Claude Code hands the Stop hook ``{"session_id", "cwd", ...}`` on
    # stdin, exactly like SessionEnd. Without it every briefing event in the
    # database is session-less, and implicit outcome learning has nothing but
    # a time window to match on — so a Stop in one chat credits another
    # chat's (or another project's) memories with its own success. Reading
    # the payload is what makes the session-scoped path the normal one.
    #
    # Deliberately *after* the transcript branch: ``--transcript-stdin``
    # reads the same stdin, and stdin can only be drained once. It must
    # never block — only read when stdin is not a TTY; empty or malformed
    # input is simply "no payload".
    hook_session = _hook_session_id()
    if hook_session and not _os.environ.get("MEMEE_SESSION"):
        # Provenance (audit actor_session, memory source_session) reads the
        # environment; stamping it here means the whole Stop shares one id.
        # Scoped to THIS command: the stamp is undone when the Click context
        # closes (normal exit or exception). A process-wide leak would make
        # every later in-process write — the MCP server's, a test's — claim
        # this Stop's session id over its own ``CLAUDE_SESSION_ID``.
        _os.environ["MEMEE_SESSION"] = hook_session
        click.get_current_context().call_on_close(
            lambda: _os.environ.pop("MEMEE_SESSION", None)
        )

    # Track the previous session-end marker so the aggregate receipt
    # (M1) can use ``[last_ended_at, now)`` as its window. We read the
    # marker BEFORE calling record_session_end (which advances it to
    # ``now``) — otherwise the window would always be empty. ``None``
    # is the safe default; the receipt module handles a fallback window
    # gracefully but here we just skip the aggregate line if we have no
    # prior marker (first session ever — there's no "previous boundary"
    # to aggregate against).
    prev_session_end = None

    try:
        # Resolve the project path. In --auto mode the hook is fired from
        # whatever CWD Claude Code launched in; that's almost always the
        # project root.
        if not project:
            project = _os.environ.get("CLAUDE_PROJECT_DIR") or _os.getcwd()
        try:
            abs_path = str(Path(project).resolve(strict=False))
        except OSError:
            abs_path = project

        # Snapshot the session's citations BEFORE anything else in the
        # auto path. The Stop hook fires this command on every Stop —
        # including chats with no diff — so this is the only reliable
        # session-end boundary we have to advance ``last_ended_at``.
        # The next SessionStart briefing reads the snapshot and prepends
        # a one-line "Last session: applied N memories" receipt.
        # Best-effort: every error is swallowed inside record_session_end;
        # we wrap again here so a failure to even open the DB doesn't
        # break the hook.
        if auto:
            try:
                # Read the previous session-end marker BEFORE we advance
                # it. The aggregate receipt (M1) uses
                # (prev_session_end, now) as its window so it covers the
                # whole task, not just the last hour.
                from memee.session_ledger import (
                    _parse_iso,
                    _read_cache,
                    record_session_end,
                )
                from memee.storage.database import (
                    get_session as _get_session,
                    init_db as _init_db,
                )

                try:
                    _cached = _read_cache()
                    if isinstance(_cached, dict):
                        prev_session_end = _parse_iso(_cached.get("ended_at"))
                except Exception:
                    prev_session_end = None

                _ledger_session = _get_session(_init_db())
                try:
                    record_session_end(_ledger_session)
                finally:
                    _ledger_session.close()
            except Exception:
                # Hook safety: never break the session.
                pass

        # Source the diff. Caller-provided wins; otherwise, in a git repo,
        # take the working-tree diff PLUS any commit that landed during this
        # session (see the module-level comment above ``_recent_commit`` for
        # why both halves matter — a diff-only or commit-only reading misses
        # exactly the two shapes real work takes). If the directory isn't a
        # git repo the subprocess returns non-zero — treat as no-op.
        if not diff_text:
            diff_parts: list[str] = []
            try:
                commit_sha, commit_msg = _recent_commit(abs_path, since=prev_session_end)
            except Exception:
                commit_sha, commit_msg = "", ""
            if commit_sha:
                try:
                    cdiff = _commit_diff(abs_path, commit_sha)
                except Exception:
                    cdiff = ""
                if cdiff.strip():
                    diff_parts.append(cdiff)
                if not commit_message:
                    # Only fills a blank — an explicit ``--commit-message``
                    # (manual mode, or a future hook upgrade) always wins.
                    commit_message = commit_msg
            try:
                # ``HEAD`` (not the index) so staged-but-uncommitted changes
                # are included too — plain ``git diff`` only ever sees the
                # unstaged half.
                proc = _sub.run(
                    ["git", "diff", "--no-color", "--unified=0", "HEAD"],
                    cwd=abs_path,
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    diff_parts.append(proc.stdout)
            except (FileNotFoundError, _sub.TimeoutExpired, OSError):
                # No git, or hung — silent no-op in auto, surface in manual.
                if not auto:
                    click.echo("memee learn: git not available or timed out", err=True)
            diff_text = "\n".join(diff_parts)

        if not diff_text.strip():
            if auto:
                # Silent no-op: hook fires on every Stop, including chats
                # with no code changes. Nothing to learn.
                return
            click.echo("memee learn: no diff to review", err=True)
            return

        from memee.engine.feedback import post_task_review
        from memee.storage.database import get_session, init_db

        session = get_session(init_db())
        result = post_task_review(
            session,
            diff_text=diff_text,
            project_path=abs_path,
            agent=agent,
            model=model,
            outcome=outcome,
            commit_message=commit_message,
            session_id=hook_session,
        )
    except Exception as e:
        # Hook safety: never break the session. Errors go to stderr,
        # exit code stays 0.
        click.echo(f"memee learn: {e}", err=True)
        return

    patterns_followed = result.get("patterns_followed", 0)
    warnings_violated = result.get("warnings_violated", 0)
    new_patterns = result.get("new_patterns", 0)

    # ``--json`` short-circuits all rendering. Useful for scripts and for
    # debugging the Stop hook from a terminal.
    if as_json:
        import json as _json

        click.echo(_json.dumps(result, default=str, sort_keys=True))
        return

    if auto:
        sentence = _format_stop_receipt(result)
        # Aggregate session receipt (M1 / v2.2.0). Two-line Stop output:
        # the aggregate line covers the whole task in counters /
        # agent-voice citation, and the single-memory line names the
        # headline memory. Together: a paragraph in two sentences.
        # The aggregate is silent when there's no signal (silence rule
        # inside ``format_session_receipt``), so a quiet task still gets
        # at most one line — never a blank "Memee: ..." prefix.
        aggregate = ""
        if prev_session_end is not None:
            try:
                from datetime import datetime, timezone

                from memee.receipts import format_session_receipt
                from memee.storage.database import (
                    get_session as _get_session2,
                    init_db as _init_db2,
                )

                _agg_session = _get_session2(_init_db2())
                try:
                    aggregate = format_session_receipt(
                        _agg_session,
                        since=prev_session_end,
                        until=datetime.now(timezone.utc),
                    ) or ""
                finally:
                    _agg_session.close()
            except Exception:
                aggregate = ""

        # Implicit outcome learning receipt (engine/outcome.py): "the
        # briefing showed these, the task went well, so they were credited".
        # Silent when nothing was learned — most Stops learn nothing.
        try:
            from memee.engine.outcome import format_receipt as _outcome_receipt

            outcome_line = _outcome_receipt(result.get("outcome_learning"))
        except Exception:
            outcome_line = ""

        # Silent unless we built at least one of the three lines.
        if not (aggregate or sentence or outcome_line):
            # v2.3.0: even on a no-op Stop we want the menubar miniapp
            # to know the hook fired — proves the loop is wired. Best-
            # effort; never raises out of the hook path.
            try:
                from memee.bar.state import record_learn
                record_learn(auto=True, outcome=result.get("outcome", outcome))
            except Exception:
                pass
            return
        click.echo("\n".join(
            line for line in (aggregate, sentence, outcome_line) if line
        ))
        # State stamp on every learn fire (auto or not) so the miniapp's
        # "last activity" line reflects reality.
        try:
            from memee.bar.state import record_learn
            record_learn(auto=auto, outcome=result.get("outcome", outcome))
        except Exception:
            pass
    else:
        click.echo(
            f"Patterns followed: {patterns_followed}\n"
            f"Warnings violated: {warnings_violated}\n"
            f"New patterns: {new_patterns}\n"
            f"Implicitly validated: {result.get('implicitly_validated', 0)}\n"
            f"Outcome: {result.get('outcome', outcome)}"
        )
        try:
            from memee.bar.state import record_learn
            record_learn(auto=False, outcome=result.get("outcome", outcome))
        except Exception:
            pass


# ── Session write-back (plan 2.1) ────────────────────────────────────────
#
# ``memee learn --transcript`` / ``--transcript-stdin`` mines a finished
# conversation. The stdin flavour is what the SessionEnd hook runs, so the
# contract there is absolute: exit 0, print nothing to stdout, and put
# every failure in a log file instead of the operator's terminal.

LEARN_LOG_NAME = "learn.log"


def _learn_log_path() -> Path:
    return Path.home() / ".memee" / LEARN_LOG_NAME


def _learn_log(message: str) -> None:
    """Append one timestamped line to ``~/.memee/learn.log``. Never raises.

    The log quotes transcript paths and endpoint errors, so it is created
    0600 (an existing file keeps its mode; ``memee doctor`` flags a wider one).
    """
    try:
        from datetime import datetime, timezone

        from memee.perms import append_private

        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        append_private(_learn_log_path(), f"{stamp} {message}\n")
    except Exception:
        pass


# ── Auto-detecting the session's own commit (Stop-hook diff sourcing) ──
#
# The 2026-09 implicit-learning audit found two compounding gaps in how
# ``--auto`` used to source its diff:
#
#   1. Plain ``git diff`` is the working tree against the *index* — it never
#      sees a staged-but-uncommitted change, so a session that ended with
#      ``git add`` and nothing else looked exactly like a no-op session.
#   2. A session that ended with ``git commit`` (the ordinary way real work
#      finishes) leaves an EMPTY working-tree diff — there is nothing left
#      to diff against the index. ``post_task_review`` was never even
#      called, so nothing downstream (including
#      ``engine.outcome.learn_from_outcome``) got a chance to run, and
#      ``commit_landed`` was always ``False`` because nothing ever supplied
#      a ``--commit-message`` from the Stop hook either.
#
# ``git diff HEAD`` folds staged + unstaged into one diff (fixes #1). The
# helpers below additionally look for a commit that landed recently enough
# to plausibly belong to *this* session and, when found, diff it on its own
# and surface its message — which is what lets ``commit_landed`` become
# ``True`` from an unmodified Stop hook (fixes #2).
_AUTO_COMMIT_LOOKBACK_MINUTES = 120


def _recent_commit(abs_path: str, since=None) -> tuple[str, str]:
    """``(sha, full_message)`` of the last commit, when it looks like this
    session's own — landed no earlier than ``since`` (or, without one, no
    earlier than :data:`_AUTO_COMMIT_LOOKBACK_MINUTES` ago). ``since`` is
    itself clamped to that same lookback: a stale session-ledger marker
    (hooks were off for days) must not turn every commit since then into
    "this session's" commit. Returns ``("", "")`` on anything that isn't a
    clean commit lookup — no repo, no commits yet, a hung/missing git.
    """
    import subprocess as _sub2
    from datetime import datetime, timedelta, timezone

    try:
        proc = _sub2.run(
            ["git", "log", "-1", "--format=%H%x1f%cI%x1f%B"],
            cwd=abs_path, capture_output=True, text=True, timeout=2.0,
        )
    except (FileNotFoundError, _sub2.TimeoutExpired, OSError):
        return "", ""
    if proc.returncode != 0 or not proc.stdout.strip():
        return "", ""
    try:
        sha, commit_iso, message = proc.stdout.split("\x1f", 2)
    except ValueError:
        return "", ""
    try:
        commit_at = datetime.fromisoformat(commit_iso.strip())
    except ValueError:
        return "", ""
    now = datetime.now(timezone.utc)
    lookback_floor = now - timedelta(minutes=_AUTO_COMMIT_LOOKBACK_MINUTES)
    floor = lookback_floor
    if since is not None:
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        # git keeps whole seconds: a commit made in the second the last session
        # ended would otherwise read as older than it.
        floor = max(since.replace(microsecond=0), lookback_floor)
    if commit_at < floor:
        return "", ""
    return sha.strip(), message.strip()


def _commit_diff(abs_path: str, sha: str) -> str:
    """Unified diff for one commit. ``git show`` diffs a parentless (root)
    commit against the empty tree on its own, so no special-casing needed."""
    import subprocess as _sub2

    try:
        proc = _sub2.run(
            ["git", "show", "--no-color", "--unified=0", "--format=", sha],
            cwd=abs_path, capture_output=True, text=True, timeout=2.0,
        )
    except (FileNotFoundError, _sub2.TimeoutExpired, OSError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _arm_hook_deadline() -> None:
    """Exit 0, silently, if a hook brief overruns ``MEMEE_BRIEF_HOOK_DEADLINE``.

    Claude Code kills a hook at its ``timeout`` (``BRIEF_HOOK_TIMEOUT``, 10 s)
    and shows the user a "timed out ... output discarded" error. On a
    saturated machine (2026-11-15: load average ~1000, seven simulators and
    an emulator) even a lexical brief can take that long. A brief that late
    is worthless anyway, so leave before the harness kills us: no output is
    exactly what a timeout would have produced, minus the error. An open
    SQLite transaction is rolled back by the journal. Default 8 s; 0 turns
    the deadline off. POSIX only (no SIGALRM on Windows).
    """
    import os
    import signal

    try:
        seconds = float(os.environ.get("MEMEE_BRIEF_HOOK_DEADLINE", "8"))
    except ValueError:
        seconds = 8.0
    if seconds <= 0 or not hasattr(signal, "setitimer"):
        return
    try:
        # Already armed (the thin hook client fell back to this in-process
        # path): keep its deadline, which counts from the hook's start.
        if signal.getitimer(signal.ITIMER_REAL)[0] > 0:
            return
    except (ValueError, OSError, AttributeError):
        pass

    def _bail(signum, frame):  # pragma: no cover - exercised in a subprocess
        os._exit(0)

    try:
        signal.signal(signal.SIGALRM, _bail)
        signal.setitimer(signal.ITIMER_REAL, seconds)
    except (ValueError, OSError):
        # Not the main thread (CliRunner in a worker thread) — no deadline.
        return

    # Disarm when the command returns. In the real hook the process ends
    # right after, but an in-process caller (CliRunner in a test run, an
    # embedding host) would otherwise be killed by a timer nobody cancelled
    # -- with exit code 0, so a test run would look green while cut short.
    # (A timer armed by someone else -- the thin hook client -- returned
    # above and stays theirs.)
    def _disarm() -> None:
        try:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
        except (ValueError, OSError):
            pass

    ctx = click.get_current_context(silent=True)
    if ctx is not None:
        ctx.call_on_close(_disarm)


def _read_hook_payload() -> dict:
    """Parse the Claude Code hook payload from stdin. ``{}`` on anything odd.

    Claude Code writes ``{"session_id", "transcript_path", "cwd", ...}``.
    Other harnesses send other shapes; a missing key is handled by the
    caller, a malformed body is treated as "no payload".
    """
    import json as _json
    import sys as _sys

    # stdin drains once, but one hook invocation may ask twice: ``brief``
    # reads the prompt, then the session id for its telemetry event. The
    # parsed payload is kept per stdin object, so a second caller sees the
    # same dict instead of an empty stream (and a new stdin — the next
    # CliRunner invoke — parses afresh).
    global _HOOK_PAYLOAD_CACHE
    stdin = _sys.stdin
    if _HOOK_PAYLOAD_CACHE is not None and _HOOK_PAYLOAD_CACHE[0] is stdin:
        return _HOOK_PAYLOAD_CACHE[1]

    payload: dict = {}
    try:
        if stdin is not None and not stdin.isatty() and _stdin_ready(stdin):
            raw = stdin.read()
            if (raw or "").strip():
                parsed = _json.loads(raw)
                if isinstance(parsed, dict):
                    payload = parsed
    except (ValueError, TypeError, OSError):
        payload = {}
    except Exception:
        payload = {}
    _HOOK_PAYLOAD_CACHE = (stdin, payload)
    return payload


def _stdin_ready(stdin, timeout: float = 0.5) -> bool:
    """True when a non-TTY stdin has data (or EOF) within ``timeout``.

    A hook always writes its payload before the command reads it. A script
    that runs ``memee brief`` inside ``$( … )`` or over ``ssh`` instead
    hands it an inherited pipe that stays open and empty, and a blocking
    ``read()`` on that hung the caller indefinitely. Streams without a real
    file descriptor (test runners' StringIO) are always ready.
    """
    try:
        fd = stdin.fileno()
    except Exception:
        return True
    try:
        import select

        ready, _, _ = select.select([fd], [], [], timeout)
        return bool(ready)
    except Exception:
        return True


#: ``(stdin object, parsed payload)`` of the last :func:`_read_hook_payload`.
_HOOK_PAYLOAD_CACHE: tuple | None = None

#: A routed briefing needs the gist of the prompt, not a pasted log. Longer
#: prompts are cut here before they reach the router's query builder.
_HOOK_PROMPT_MAX_CHARS = 2000


def _hook_prompt() -> str:
    """The user's prompt from a UserPromptSubmit payload, or ``""``.

    Claude Code hands the prompt to the hook on stdin as ``{"prompt": …}``;
    it exports no environment variable carrying it. The hook command used to
    pass ``--task "$CLAUDE_USER_PROMPT"``, a variable that never existed, so
    every per-prompt briefing routed on an empty task — 1457 of 2844 briefs
    in a real brain, all showing the same unrelated bullet. Never raises.
    """
    return _clean_hook_prompt(_hook_prompt_routed())


def _hook_prompt_routed() -> str:
    """The payload prompt with pastes capped (``brief_trim``), not yet
    cleaned of harness blocks. Stdlib-only: ``brief`` decides "chit-chat"
    on it before the storage layer is imported. Never raises."""
    try:
        prompt = _read_hook_payload().get("prompt")
    except Exception:
        return ""
    if not isinstance(prompt, str):
        return ""
    # Route on the user's own words plus a capped prefix of any pasted block.
    try:
        from memee.engine.brief_trim import prompt_for_routing
        prompt = prompt_for_routing(prompt)
    except Exception:
        pass
    return prompt


def _clean_hook_prompt(prompt: str) -> str:
    """Drop harness traffic from a routed prompt and cap its length."""
    if not prompt:
        return ""
    # The harness files its own traffic as prompts too — subagent
    # ``<task-notification>`` blocks, system reminders, slash-command echoes.
    # Routing a briefing on those surfaces memories about the notification
    # text; the transcript miner's cleaner drops exactly that material.
    try:
        from memee.engine.transcript import _clean
        prompt = _clean(prompt)
    except Exception:
        prompt = prompt.strip()
    return prompt[:_HOOK_PROMPT_MAX_CHARS]


def _session_start_notice(
    session, task: str, hook_event: str | None = None
) -> str | None:
    """Proactive lines for a SessionStart hook run, else ``None``.

    Gated on the hook payload naming the ``SessionStart`` event and on there
    being no task: a per-prompt brief carries a prompt, and a human typing
    ``memee brief`` carries no hook payload — neither may consume the
    once-only notices. ``hook_event`` overrides reading the payload from
    stdin (the server's hook endpoint has it from the request). Never raises.
    """
    if task:
        return None
    try:
        if hook_event is None:
            hook_event = _read_hook_payload().get("hook_event_name")
        if hook_event != "SessionStart":
            return None
        from memee.engine.proactive import session_start_notice

        return session_start_notice(session)
    except Exception:
        return None


def _hook_session_id() -> str:
    """The conversation id, from the environment or the hook payload on stdin.

    ``MEMEE_SESSION`` / ``CLAUDE_SESSION_ID`` win when set (and are checked
    first so the common case never touches stdin at all). Otherwise Claude
    Code's Stop / UserPromptSubmit payload is read — the same
    ``{"session_id", "cwd", ...}`` shape SessionEnd already parses.

    Never blocks and never raises: :func:`_read_hook_payload` reads only when
    stdin is not a TTY and treats anything unparseable as no payload. Returns
    ``""`` when the harness exports nothing.
    """
    from memee.provenance import current_session

    known = current_session()
    if known:
        return known
    try:
        return str(_read_hook_payload().get("session_id") or "").strip()[:255]
    except Exception:
        return ""


def _run_transcript_learn(
    *,
    transcript_path: str = "",
    from_stdin: bool = False,
    project: str = "",
    agent: str = "",
    as_json: bool = False,
) -> None:
    """Mine one transcript. Silent on stdout unless ``--json`` was asked for.

    The summary goes to stderr because Claude Code renders hook *stdout*
    into the conversation, and a write-back report is operator business,
    not agent context.
    """
    import json as _json
    import os as _os

    session_id = _os.environ.get("CLAUDE_SESSION_ID", "")
    try:
        if from_stdin:
            payload = _read_hook_payload()
            transcript_path = (
                transcript_path
                or str(payload.get("transcript_path") or "")
            )
            session_id = str(payload.get("session_id") or session_id)
            project = project or str(payload.get("cwd") or "")

        if not project:
            project = _os.environ.get("CLAUDE_PROJECT_DIR") or _os.getcwd()

        if not transcript_path:
            _learn_log("transcript: no transcript_path supplied")
            if not from_stdin:
                click.echo("memee learn: no transcript path given", err=True)
            return

        path = Path(transcript_path).expanduser()
        if not path.exists():
            _learn_log(f"transcript: missing file {path}")
            if not from_stdin:
                click.echo(f"memee learn: transcript not found: {path}", err=True)
            return

        from memee.engine.transcript import (
            format_learn_report,
            learn_from_transcript,
        )
        from memee.storage.database import get_session, init_db

        db = get_session(init_db())
        try:
            report = learn_from_transcript(
                db, path,
                project=project,
                agent=agent or _os.environ.get("MEMEE_AGENT", "") or "session-learn",
                session_id=session_id,
                client=_os.environ.get("MEMEE_CLIENT", ""),
            )
        finally:
            try:
                db.close()
            except Exception:
                pass

        # Registry: the catch-up miner must never re-mine what this hook
        # already handled. Best-effort — a registry write failure costs one
        # re-mine later (which the gate and the episode marker dedup).
        from memee.engine.transcript import (
            mark_transcript_mined,
            transcript_session_id,
        )

        mark_transcript_mined(
            path,
            session_id=session_id or transcript_session_id(path),
            turns=int(report.get("turns", 0) or 0),
        )

        if as_json:
            click.echo(_json.dumps(report, default=str, sort_keys=True))
            return
        line = format_learn_report(report)
        _learn_log(line)
        # Silent when the transcript taught nothing — a SessionEnd hook
        # that prints on every session is a hook the operator turns off.
        if report.get("candidates"):
            click.echo(line, err=True)
    except Exception as exc:  # hook safety: never fail loudly
        _learn_log(f"transcript: {type(exc).__name__}: {exc}")
        if not from_stdin:
            click.echo(f"memee learn: {exc}", err=True)


def _run_catch_up(
    *,
    max_files: int = 5,
    budget_seconds: float = 8.0,
    dry_run: bool = False,
    since_days: float | None = None,
    agent: str = "",
    as_json: bool = False,
) -> None:
    """``memee learn --catch-up``: mine the transcripts SessionEnd missed.

    Same contract as the SessionEnd hook — exit 0 always, nothing on stdout
    unless ``--dry-run`` (or ``--json``) asked for it, every failure into
    ``~/.memee/learn.log``. It is wired as a second SessionStart hook, so a
    line on stdout would land in the agent's context.
    """
    import json as _json
    import os as _os

    try:
        from memee.engine.transcript import (
            catch_up,
            format_catch_up_plan,
            format_catch_up_report,
        )
        from memee.storage.database import get_session, init_db

        db = get_session(init_db())
        try:
            report = catch_up(
                db,
                max_files=max_files,
                max_age_days=since_days,
                budget_seconds=budget_seconds,
                dry_run=dry_run,
                agent=agent or _os.environ.get("MEMEE_AGENT", "") or "session-learn",
                client=_os.environ.get("MEMEE_CLIENT", ""),
                log=_learn_log,
            )
        finally:
            try:
                db.close()
            except Exception:
                pass

        if as_json:
            click.echo(_json.dumps(report, default=str, sort_keys=True))
            return
        if dry_run:
            click.echo(format_catch_up_plan(report))
            return
        # A hook run: stdout stays empty. The summary is already in
        # learn.log; echo it to stderr only when something actually happened,
        # so a no-op start costs the operator nothing.
        if report.get("mined") or report.get("errors"):
            click.echo(f"memee learn: {format_catch_up_report(report)}", err=True)
    except Exception as exc:  # hook safety: never fail loudly
        _learn_log(f"catch-up: {type(exc).__name__}: {exc}")
        if dry_run:
            click.echo(f"memee learn: {exc}", err=True)


#: ``memee learn --drain --until-empty`` default wall budget: under the
#: 30-minute LaunchAgent cadence, so runs never overlap.
DEFAULT_UNTIL_EMPTY_SECONDS = 1500.0


def _run_session_llm_drain(
    *,
    limit: int = 5,
    session_filter: str = "",
    dry_run: bool = False,
    agent: str = "",
    as_json: bool = False,
    until_empty: bool = False,
    max_seconds: float | None = None,
    concurrency: int | None = None,
) -> None:
    """``memee learn --drain``: the session-LLM worker.

    Unlike ``--auto``/``--catch-up``, this is not meant to run from a hook
    (it can block on a local model that is slow or temporarily down), so it
    is allowed to print normally and exit non-silently — an operator or a
    LaunchAgent runs this, not Claude Code's harness.
    """
    import json as _json
    import os as _os
    from datetime import datetime as _dt
    from datetime import timezone as _tz

    def _emit(line: str) -> None:
        # stdout is the LaunchAgent's drain.log: timestamp every line there,
        # like learn.log, or a week of "endpoint down" is undatable.
        _learn_log(line)
        stamp = _dt.now(_tz.utc).isoformat(timespec="seconds")
        click.echo(f"{stamp} {line}")

    try:
        from memee.engine import session_llm
        from memee.engine.session_llm import format_drain_report
        from memee.storage.database import get_session, init_db

        kw = dict(
            limit=limit,
            session_filter=session_filter or None,
            dry_run=dry_run,
            agent=agent or _os.environ.get("MEMEE_AGENT", "") or "session-learn",
            client=_os.environ.get("MEMEE_CLIENT", ""),
            until_empty=until_empty,
            max_seconds=max_seconds,
            concurrency=concurrency,
        )
        db = get_session(init_db())
        try:
            if until_empty:
                # A periodic worker must be cheap: an empty queue costs no
                # request at all, a busy box one short probe per endpoint,
                # and a live one is pinned for the whole run.
                if kw["max_seconds"] is None:
                    kw["max_seconds"] = DEFAULT_UNTIL_EMPTY_SECONDS
                report = session_llm.drain_if_alive(db, **kw)
                if not dry_run and not report.get("endpoint_down"):
                    from memee.engine import currency, gloss

                    # New notes become findable in the user's other language
                    # within the half hour (off without MEMEE_SEARCH_LANGUAGES).
                    glossed = gloss.dream_pass(db, max_seconds=300)
                    if glossed:
                        _emit(f"glosses: {glossed} written")
                    changed = currency.dream_pass(db, max_seconds=300)
                    if changed:
                        _emit(f"currency: {changed} notes corrected by a newer one")
            else:
                report = session_llm.drain(db, **kw)
        finally:
            try:
                db.close()
            except Exception:
                pass

        if as_json:
            click.echo(_json.dumps(report, default=str, sort_keys=True))
            return

        if report.get("queue_empty"):
            _emit("session-llm drain: queue empty, nothing to do (exit 0)")
            return
        if report.get("endpoint_down"):
            why = "; ".join(report.get("probe") or [])
            _emit(
                "session-llm drain: endpoint down, nothing to do (exit 0)"
                + (f" [{why}]" if why else "")
            )
            return

        line = format_drain_report(report)
        ep = report.get("endpoint")
        if ep:
            line += f" via {ep.get('role')} {ep.get('base_url')} ({ep.get('model')})"
        _emit(line)
        if dry_run:
            for detail in report.get("details", []):
                sid = detail["session_id"][:8]
                for item in detail.get("items", []) or []:
                    click.echo(
                        f"  [{sid}] {item.get('type', 'lesson')} "
                        f"({item.get('scope', 'project')}): {item.get('title', '')}"
                    )
                judge = detail.get("judge") or {}
                for v in judge.get("accepted", []) or []:
                    click.echo(
                        f"  [{sid}] would record {v['verdict']} [mem:{v['short']}] "
                        f"{v.get('title', '')[:60]} — \"{v.get('quote', '')[:80]}\""
                    )
                if judge.get("dropped"):
                    why = ", ".join(f"{k} {n}" for k, n in sorted(judge["dropped"].items()))
                    click.echo(f"  [{sid}] dropped verdicts: {why}")
    except Exception as exc:  # never crash the CLI over a worker failure
        _learn_log(f"drain: {type(exc).__name__}: {exc}")
        click.echo(f"memee learn --drain: {exc}", err=True)


# ── Stop hook receipt ────────────────────────────────────────────────────
#
# Render a single ≤120-char English sentence describing the most-significant
# thing that happened in this Stop. Returns ``""`` when nothing notable
# happened — the caller stays silent in that case.


def _format_stop_receipt(result: dict) -> str:
    """Build the one-line Stop receipt from a ``post_task_review`` result.

    Significance order, highest first:

      1. MISTAKE_MADE         (warning ignored AND task failed)
      2. WARNING_INEFFECTIVE  (warning ignored, task succeeded — got lucky)
      3. KNOWLEDGE_REUSED     (agent applied a known canon)
      4. (future) NEW_PATTERN (Memee learned something)

    Format:
      ``Memee: warning ignored — "<title>" was hit (<kind>). [mem:xxxxxxxx]``
      ``Memee: reused "<title>" (canon). [mem:xxxxxxxx]``
      ``Memee: learned "<title>" as hypothesis. [mem:xxxxxxxx]``

    The title is truncated to 60 chars + ``…`` if longer. The whole
    sentence is capped at 120 chars; if a freak combination would push it
    over we trim the title harder until it fits.
    """
    kind = result.get("most_significant_kind")
    title = result.get("most_significant_memory_title") or ""
    mem_id = result.get("most_significant_memory_id") or ""
    # v2.1.1: read the actual maturity from the result so we don't tag
    # a freshly-validated memory as "(canon)". Falls back to "canon" only
    # when the engine didn't supply one (older callers; also safe).
    maturity = (result.get("most_significant_memory_maturity") or "canon").lower()

    if not kind or not mem_id:
        # Nothing notable — silent no-op. Even if the structured counts
        # are non-zero, without a concrete memory row we can't honestly
        # name what happened, so we stay quiet rather than fabricate.
        return ""

    short_id = mem_id[:8]
    truncated_title = _truncate_title(title, 60)

    # Match against ImpactType *string values*. We import here so the CLI
    # doesn't pay the engine import cost on commands that don't need it.
    from memee.engine.impact import ImpactType

    if kind == ImpactType.MISTAKE_MADE.value:
        sentence = (
            f'Memee: warning ignored — "{truncated_title}" was hit '
            f"(mistake_made). [mem:{short_id}]"
        )
    elif kind == ImpactType.WARNING_INEFFECTIVE.value:
        sentence = (
            f'Memee: warning ignored — "{truncated_title}" was hit '
            f"(warning_ineffective). [mem:{short_id}]"
        )
    elif kind == ImpactType.KNOWLEDGE_REUSED.value:
        sentence = (
            f'Memee: reused "{truncated_title}" ({maturity}). '
            f"[mem:{short_id}]"
        )
    else:
        # Forward-compat: any other kind (incl. future NEW_PATTERN) reads
        # as a learning event. Keeps the renderer total — never raises,
        # never returns ``None`` for a known result shape.
        sentence = (
            f'Memee: learned "{truncated_title}" as hypothesis. '
            f"[mem:{short_id}]"
        )

    # Hard cap — the receipt is read in a single terminal line. If a long
    # title pushed us over 120 chars, shrink the title further until we fit.
    while len(sentence) > 120 and len(truncated_title) > 8:
        truncated_title = _truncate_title(truncated_title, len(truncated_title) - 8)
        sentence = sentence.replace(
            sentence.split('"', 2)[1], truncated_title
        ) if '"' in sentence else sentence
        # Defensive: rebuild from scratch in case the in-place replace
        # didn't shorten it (e.g. title contained quotes).
        if len(sentence) > 120:
            if kind == ImpactType.MISTAKE_MADE.value:
                sentence = (
                    f'Memee: warning ignored — "{truncated_title}" '
                    f"was hit (mistake_made). [mem:{short_id}]"
                )
            elif kind == ImpactType.WARNING_INEFFECTIVE.value:
                sentence = (
                    f'Memee: warning ignored — "{truncated_title}" '
                    f"was hit (warning_ineffective). [mem:{short_id}]"
                )
            elif kind == ImpactType.KNOWLEDGE_REUSED.value:
                sentence = (
                    f'Memee: reused "{truncated_title}" ({maturity}). '
                    f"[mem:{short_id}]"
                )
            else:
                sentence = (
                    f'Memee: learned "{truncated_title}" as hypothesis. '
                    f"[mem:{short_id}]"
                )

    return sentence


def _truncate_title(title: str, max_chars: int) -> str:
    """Truncate a memory title to ``max_chars`` characters.

    Adds an ellipsis (``…``) when truncated. The ellipsis is one char so
    the visible result is exactly ``max_chars`` characters long. Empty /
    short titles pass through unchanged.
    """
    if len(title) <= max_chars:
        return title
    if max_chars <= 1:
        return "…"
    return title[: max_chars - 1] + "…"


@cli.command()
@click.option(
    "--transport", type=click.Choice(["stdio", "http"]), default="stdio",
    show_default=True,
    help="stdio for one-process-per-client harnesses; http for a shared "
         "server (tailnet, Osaurus, Claude connectors).",
)
@click.option("--host", default=serve_http_mod.DEFAULT_HOST, show_default=True,
              help="HTTP bind address. Non-loopback requires auth.")
@click.option("--port", default=serve_http_mod.DEFAULT_PORT, show_default=True,
              type=int, help="HTTP port.")
@click.option(
    "--path-secret", default="",
    help="Mount the endpoint at /<secret>/mcp (env MEMEE_PATH_SECRET). For "
         "connectors that cannot send an Authorization header.",
)
@click.option(
    "--public-url", default="",
    help="Externally reachable base URL, e.g. https://host.ts.net (env "
         "MEMEE_PUBLIC_URL). Enables OAuth 2.1 — metadata, dynamic client "
         "registration, PKCE — for Claude.ai and ChatGPT connectors.",
)
def serve(transport, host, port, path_secret, public_url):
    """Start Memee as an MCP server (stdio by default, or streamable HTTP).

    \b
    memee serve                                   # stdio, Claude Code / Desktop
    memee serve --transport http                  # 127.0.0.1:7877/mcp
    MEMEE_TOKEN=… memee serve --transport http --host 100.x.y.z
    memee serve --transport http --path-secret <secret>   # /<secret>/mcp
    memee serve --transport http --public-url https://host.ts.net   # OAuth 2.1

    Binding off-loopback without MEMEE_TOKEN, --path-secret or --public-url
    is refused. See docs/remote-serve.md for the full remote setup.
    """
    if transport == "stdio":
        # One server per machine: relay to it when it runs (memee.mcp_bridge).
        from memee.mcp_bridge import run_if_shared

        if run_if_shared():
            return

    from memee.mcp_server import mcp

    # Long-lived process: embed memories at write time instead of deferring
    # to the nightly dream backfill (see embeddings.write_time_embedding_ok).
    # setdefault so an operator's explicit MEMEE_EMBED_AT_WRITE=0 still wins,
    # and it's an env var (not just the in-process flag) so it survives into
    # any subprocess this server spawns.
    os.environ.setdefault("MEMEE_EMBED_AT_WRITE", "1")
    from memee.engine.embeddings import (
        enable_write_time_embedding, warm_model_async)
    enable_write_time_embedding()
    warm_model_async()

    # Ensure the schema is current before serving. get_engine() (used by the
    # request path) only stamps alembic; it does not create new tables or add
    # columns to an existing DB, so an upgraded server would otherwise serve
    # against a stale schema (missing realm/sensitivity, episodes, …) until
    # something else ran init_db. This makes `serve` a safe upgrade point.
    try:
        from memee.storage.database import init_db
        init_db()
    except Exception as exc:  # never let migration noise take the server down
        sys.stderr.write(f"[memee] schema check skipped: {exc}\n")

    # MCP stdio means stdout is the wire protocol — never log there. Stderr
    # is harness-visible in most clients (Claude Code surfaces it in
    # `/mcp servers`). Best-effort, swallow all errors.
    try:
        from memee.update_check import check, format_notice

        notice = format_notice(check())
        if notice:
            sys.stderr.write(f"[memee] {notice}\n")
    except Exception:
        pass

    if transport == "http":
        try:
            serve_http_mod.serve_http(
                host=host, port=port, path_secret=path_secret,
                public_url=public_url, server=mcp,
            )
        except serve_http_mod.TransportConfigError as exc:
            raise click.ClickException(str(exc)) from exc
        return

    mcp.run(transport="stdio")


# ── Demo ──


@cli.command()
@click.option("--weeks", "-w", default=52, help="Weeks to simulate")
def demo(weeks):
    """Generate enterprise-scale demo data."""
    from memee.demo import generate_demo_data

    click.echo("Generating demo data...")
    generate_demo_data(weeks=weeks)
    click.echo("Done! Run 'memee status' for a summary or 'memee benchmark' to score.")


@cli.command()
@click.option("--format", "fmt", type=click.Choice(["md", "csv"]), default="md",
              help="Output format (markdown or CSV)")
@click.option("--type", "memory_type", default=None,
              help="Only export this memory type (pattern/lesson/anti_pattern/decision)")
@click.option("--include-staged", is_flag=True, default=False,
              help="Include staged (withheld) memories")
@click.option("--output", "-o", type=click.Path(), default=None,
              help="Write to a file instead of stdout")
def export(fmt, memory_type, include_staged, output):
    """Export the knowledge base to Markdown or CSV (provenance + links)."""
    from pathlib import Path

    from memee.engine.export import export_memories
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        rendered = export_memories(
            session, fmt, memory_type=memory_type, include_staged=include_staged,
        )
    finally:
        session.close()

    if output:
        Path(output).write_text(rendered, encoding="utf-8")
        click.echo(f"Wrote {output}")
    else:
        click.echo(rendered, nl=False)


# ── Connector (Claude / ChatGPT apps) ──


@cli.group()
def connector():
    """Set up Memee as a remote connector for the Claude / ChatGPT apps.

    `memee connector up` starts the HTTP server as a LaunchAgent, opens a
    Tailscale Funnel, and prints the URL + owner code to paste into the
    app. macOS-only for now.
    """


@connector.command("up")
@click.option("--port", default=7877, show_default=True, type=int,
              help="Local port the server binds (127.0.0.1).")
@click.option(
    "--adopt", is_flag=True,
    help="If another LaunchAgent is already serving this port, stop it "
         "(launchctl bootout — its plist file is left on disk) and proceed.",
)
def connector_up_cmd(port, adopt):
    """Bring the connector up: server + Funnel + URL + owner code."""
    from memee.connector import connector_up
    result = connector_up(port=port, adopt=adopt)
    if not result.get("ok"):
        raise click.ClickException(result.get("message", "connector setup failed"))
    click.echo(f"\n  \033[32m✓\033[0m {result['message']}")
    click.echo(f"    URL:        \033[96m{result['url']}\033[0m")
    click.echo(f"    Owner code: \033[96m{result.get('owner_code', '')}\033[0m\n")
    if result.get("adopted"):
        click.echo(
            "  \033[33m!\033[0m Stopped duplicate agent(s): "
            + ", ".join(result["adopted"])
        )
    for line in result.get("steps", []):
        click.echo(f"  {line}")
    if not result.get("funnel"):
        click.echo("\n  \033[33m!\033[0m Funnel not confirmed — check: tailscale funnel status")


@connector.command("status")
def connector_status_cmd():
    """Show connector status: server loaded? Funnel open? authorized?"""
    from memee.connector import connector_status
    info = connector_status()
    if not info.get("supported"):
        click.echo("  connector is macOS-only for now.")
        return
    if not info.get("installed"):
        click.echo("  \033[33m!\033[0m Not set up. Run: memee connector up")
        return
    def dot(b): return "\033[32m✓\033[0m" if b else "\033[33m!\033[0m"
    click.echo(f"  {dot(info.get('loaded'))} server loaded")
    click.echo(f"  {dot(info.get('funnel'))} Funnel open")
    click.echo(f"  {dot(info.get('authorized'))} authorized")
    if info.get("url"):
        click.echo(f"    URL: {info['url']}")
    duplicates = info.get("duplicate_agents") or []
    if duplicates:
        labels = ", ".join(d["label"] for d in duplicates)
        click.echo(
            f"\n  \033[31m✗\033[0m Another LaunchAgent is also serving this "
            f"port: {labels}\n"
            "    This is how a connector crash-loops. Fix: "
            "memee connector up --adopt"
        )
    log_bytes = info.get("log_bytes") or 0
    if log_bytes > 10 * 1024 * 1024:
        click.echo(
            f"  \033[33m!\033[0m connector.log is {log_bytes // (1024*1024)} MB "
            "— will rotate on the next `connector up` / server start."
        )


@connector.command("code")
@click.option("--rotate", is_flag=True, help="Generate a new owner code.")
def connector_code_cmd(rotate):
    """Print the owner code (or rotate it with --rotate)."""
    from memee.connector import connector_code
    try:
        click.echo(connector_code(rotate=rotate))
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc


@connector.command("rotate-code")
def connector_rotate_code_cmd():
    """Regenerate the owner code.

    Live OAuth grants keep working — they hold tokens, not the code — but
    every *future* authorization needs the new one.
    """
    from memee.connector import connector_code
    try:
        code = connector_code(rotate=True)
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"  \033[32m✓\033[0m Owner code rotated: \033[96m{code}\033[0m")


@connector.command("down")
@click.option("--port", default=7877, show_default=True, type=int)
def connector_down_cmd(port):
    """Stop the connector: close the Funnel, remove the LaunchAgent."""
    from memee.connector import connector_down
    click.echo(f"  {connector_down(port=port).get('message', 'done')}")


# ── Brain (namespace + policy) ──


@cli.group()
def brain():
    """Manage memory brains (namespaces) and their sharing policy.

    A brain is an isolated memory namespace (set the active one with the
    global --brain flag or MEMEE_BRAIN). Its policy controls which realms
    are shared across agents — personal is withheld by default.
    """


@brain.command("policy")
@click.pass_context
def brain_policy_show(ctx):
    """Show the active brain's sharing policy."""
    import json as _json

    from memee.storage.brains import ensure_brain
    from memee.storage.database import get_session, init_db
    from memee.storage.models import current_brain_id
    from memee.storage.realms import current_brain_policy

    session = get_session(init_db())
    try:
        ensure_brain(session, os.environ.get("MEMEE_BRAIN", "default"))
        bid = current_brain_id()
        pol = current_brain_policy(session)
        click.echo(f"Brain: {bid}")
        click.echo(_json.dumps(pol, indent=2, ensure_ascii=False))
    finally:
        session.close()


@brain.command("set-sharing")
@click.argument("realm_name", type=click.Choice(["personal", "professional", "project"]))
@click.argument("state", type=click.Choice(["on", "off"]))
def brain_set_sharing(realm_name, state):
    """Allow or forbid sharing a realm across agents (e.g. personal on)."""
    from memee.storage.brains import ensure_brain
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Brain, current_brain_id

    session = get_session(init_db())
    try:
        ensure_brain(session, os.environ.get("MEMEE_BRAIN", "default"))
        b = session.get(Brain, current_brain_id())
        pol = dict(b.policy or {})
        sharing = dict(pol.get("sharing", {}))
        sharing[realm_name] = (state == "on")
        pol["sharing"] = sharing
        b.policy = pol
        session.commit()
        click.echo(f"Brain {current_brain_id()}: sharing[{realm_name}] = {state}")
    finally:
        session.close()


@cli.command("edition")
@click.pass_context
def edition_status(ctx):
    """Show the active edition (personal | pro) and personal-realm status."""
    from memee.edition import current_edition, edition_defaults
    from memee.storage.brains import ensure_brain
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        ensure_brain(session, os.environ.get("MEMEE_BRAIN", "default"))
        ed = current_edition(session)
        allowed = edition_defaults(ed)["allowed_realms"]
        click.echo(f"Edition: {ed}")
        click.echo(
            "Personal realm: "
            + ("enabled" if "personal" in allowed else "DISABLED (org policy)")
        )
    finally:
        session.close()


# ── Episodes & profile (F2 — personal layer) ──


@cli.group()
def episode():
    """Episodic memory — what happened, when, why."""


@episode.command("record")
@click.argument("title")
@click.option("--summary", "-s", default="")
@click.option("--detail", "-d", default="")
@click.option("--project", "-p", default="")
@click.option("--outcome", default="")
@click.option("--realm", default="", help="personal|project|professional (auto if unset)")
def episode_record_cmd(title, summary, detail, project, outcome, realm):
    """Record something that happened."""
    from memee.engine.episodes import record_episode
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        ep = record_episode(
            session, title, summary, detail=detail,
            project=project or None, outcome=outcome or None, realm=realm or None,
        )
        click.echo(f"Recorded episode {ep.id[:8]} ({ep.realm}/{ep.sensitivity})")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


@episode.command("from-commit")
@click.argument("message")
@click.option("--sha", default="", help="Commit sha to cross-reference in refs.")
@click.option("--project", "-p", default="", help="Project path (default: cwd)")
@click.option(
    "--file", "files", multiple=True,
    help="A file the commit touched; repeatable. Listed in the summary.",
)
@click.option("--actor", default="", help="Who committed (default: current agent)")
def episode_from_commit_cmd(message, sha, project, files, actor):
    """Record a commit as an episode (subject → title, body + files → summary).

    Opt-in on purpose: `memee learn --commit-message "..."` mines the same
    commit for *lessons*, this records that the commit *happened*. Pair them
    when you want both:

        memee learn --commit-message "$(git log -1 --pretty=%B)"
        memee episode from-commit "$(git log -1 --pretty=%B)" \\
            --sha "$(git rev-parse HEAD)"
    """
    import os as _os

    from memee.engine.episodes import episode_from_commit
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        ep = episode_from_commit(
            session, message,
            project=project or _os.getcwd(),
            files=list(files) or None,
            actor=actor,
            sha=sha,
        )
        click.echo(f"Recorded episode {ep.id[:8]} ({ep.realm}/{ep.sensitivity}) — {ep.title}")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


@cli.command("timeline")
@click.option("--project", "-p", default="")
@click.option("--realm", default="")
@click.option("--personal/--no-personal", default=False, help="include personal episodes")
@click.option("--limit", "-n", default=20)
def timeline_cmd(project, realm, personal, limit):
    """Show the episode timeline."""
    from memee.engine.episodes import timeline
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        rows = timeline(
            session, project=project or None, realm=realm or None,
            include_personal=personal, limit=limit,
        )
        if not rows:
            click.echo("No episodes.")
        for e in rows:
            when = e.occurred_at.date() if e.occurred_at else "?"
            tail = f" — {e.outcome}" if e.outcome else ""
            click.echo(f"{when}  [{e.realm}] {e.title}{tail}")
    finally:
        session.close()


@cli.group()
def profile():
    """Editable 'about me' profile (personal realm)."""


@profile.command("set")
@click.argument("topic")
@click.argument("content")
@click.option("--pin/--no-pin", default=None)
@click.option("--project", "-p", default=None,
              help="The project this is about. --project \"\" = everywhere.")
def profile_set_cmd(topic, content, pin, project):
    """Set or update a profile fact."""
    from memee.engine.profile import set_fact
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        f = set_fact(session, topic, content, pinned=pin, project=project)
        deduped_from = getattr(f, "_memee_deduped_from_topic", None)
        if deduped_from:
            method = getattr(f, "_memee_dedup_method", None) or "content"
            score = getattr(f, "_memee_dedup_score", 0.0) or 0.0
            click.echo(
                f"'{deduped_from}' matches existing fact '{f.topic}' "
                f"({method} similarity {score:.2f}) — updated '{f.topic}' "
                "instead of adding a new topic."
            )
        else:
            click.echo(
                f"Set '{f.topic}'" + (" (pinned)" if f.pinned else "")
                + (f" [{f.project}]" if f.project else "")
            )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


@profile.command("dedupe")
@click.option(
    "--apply", "apply_", is_flag=True, default=False,
    help="Actually consolidate the duplicates. Default is a dry-run report.",
)
@click.option(
    "--judge", is_flag=True, default=False,
    help="Also resolve the ambiguous grey band (below the fixed dedup "
         "threshold) by asking a local LLM per pair.",
)
def profile_dedupe_cmd(apply_, judge):
    """Find (and, with --apply, consolidate) near-duplicate profile facts.

    Same content under different topic names — e.g. one delegation
    preference recorded as both ``agent_cost_preference`` and
    ``subagent_cost_preference`` — collapses onto the older topic. See
    ``engine.profile.dedupe_profile_facts``. ``--judge`` additionally asks a
    local LLM about pairs below the fixed threshold — real duplicates worded
    differently enough that cosine/lexical similarity alone can't tell them
    from two unrelated facts (see ``engine.dedup_judge``).
    """
    from memee.engine.profile import dedupe_profile_facts
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        stats = dedupe_profile_facts(session, dry_run=not apply_)

        verb = "Would consolidate" if stats["dry_run"] else "Consolidated"
        click.echo(f"{verb} {stats['found']} duplicate pair(s)")
        for pair in stats["pairs"]:
            click.echo(
                f"  '{pair['drop_topic']}' → '{pair['keep_topic']}' "
                f"({pair['method']} similarity {pair['score']:.2f})"
            )
        if stats["dry_run"] and stats["found"]:
            click.echo("\nRun with --apply to consolidate these.")

        if judge:
            from memee.engine.dedup_judge import run_profile_dedup_judge

            jstats = run_profile_dedup_judge(session, apply=apply_)
            jverb = "Would consolidate" if not apply_ else "Consolidated"
            click.echo(
                f"\nLLM judge: {jstats['candidates']} grey-band pair(s), "
                f"{jstats['judged']} judged ({jstats['same']} same / "
                f"{jstats['different']} different), "
                f"{jstats['skipped_cached']} already cached."
            )
            if jstats["endpoint_unreachable"]:
                click.echo("LLM endpoint unreachable — grey-band pairs left unresolved.")
            for pair in jstats["pairs"]:
                click.echo(
                    f"  {jverb}: '{pair['drop_topic']}' → '{pair['keep_topic']}' "
                    f"(llm-judge similarity {pair['score']:.2f})"
                )
            if not apply_ and jstats["same"]:
                click.echo("\nRun with --apply to consolidate these too.")
    finally:
        session.close()


@profile.command("synthesize")
@click.option("--dry-run", is_flag=True,
              help="Ask the model and print the proposals; stage nothing.")
@click.option("--force", is_flag=True,
              help="Ignore the weekly day gate and the once-a-week guard.")
def profile_synthesize_cmd(dry_run, force):
    """Let the local model propose profile facts into the staging pen.

    What dream runs weekly: reads recent episodes + personal memories,
    proposes durable facts about how you work, and STAGES them (personal
    realm, never live). Review with `memee stage review`. Needs a configured
    endpoint (MEMEE_LLM_BASE_URL or MEMEE_SESSION_LLM_BASE_URL).
    """
    from memee.engine.profile_synth import run_profile_synthesis

    session = _db_session()
    result = run_profile_synthesis(session, dry_run=dry_run, force=force)
    click.echo(f"profile synthesis: {result['status']}"
               + (f" ({result['reason']})" if result.get("reason") else ""))
    if result["status"] == "done":
        verb = "would stage" if dry_run else "staged"
        click.echo(
            f"  proposed {result['proposed']}, {verb} "
            f"{len(result['titles'])}, duplicates {result['duplicates']}, "
            f"rejected {result['rejected']}"
        )
        for title in result["titles"]:
            click.echo(f"  - {title}")
        if result["staged"]:
            click.echo("  Review with `memee stage review`.")


@profile.command("show")
def profile_show_cmd():
    """Show the profile."""
    from memee.engine.profile import get_profile
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        rows = get_profile(session)
        if not rows:
            click.echo("Profile is empty. Add facts with `memee profile set`.")
        for f in rows:
            scope = f"[{f.project}] " if f.project else ""
            click.echo(("* " if f.pinned else "  ") + f"{scope}{f.topic}: {f.content}")
    finally:
        session.close()


@profile.command("scope")
@click.argument("topic")
@click.argument("project", default="")
def profile_scope_cmd(topic, project):
    """Tie a fact to one PROJECT; without PROJECT it applies everywhere."""
    from memee.engine.profile import get_fact, set_fact

    session = _db_session()
    fact = get_fact(session, topic)
    if fact is None:
        raise click.ClickException(f"no such topic: {topic}")
    set_fact(session, topic, fact.content, project=project)
    click.echo(f"'{topic}' applies " + (f"in {project}" if project else "everywhere"))


@profile.command("remove")
@click.argument("topic")
def profile_remove_cmd(topic):
    """Remove a profile fact."""
    from memee.engine.profile import remove_fact
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        click.echo("Removed." if remove_fact(session, topic) else "No such topic.")
    finally:
        session.close()


# ── Persona (portable AI persona — prime a fresh agent) ──


@cli.group()
def persona():
    """Portable AI persona — prime a fresh agent so it works like it knows you."""


@persona.command("show")
@click.option("--include-personal", is_flag=True,
              help="Include personal-realm knowledge (for your own private agents).")
@click.option("--budget", type=int, default=None,
              help="Token budget for the persona (default ~2000).")
@click.option("--task", default=None,
              help="Route principles + knowledge to this task (identity always kept).")
@click.option("--project", "project_path", default=None,
              help="Keep another project's still-unvalidated decisions/anti-patterns "
                   "out of 'How they work'/'What they know' (see the router's "
                   "stay-home rule). Defaults to unfiltered — global persona.")
@click.option("--llm", is_flag=True,
              help="Let a local model phrase the voice card (falls back to heuristics).")
def persona_show_cmd(include_personal, budget, task, project_path, llm):
    """Preview the persona priming document in the terminal."""
    from memee.engine.persona import build_persona
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        click.echo(build_persona(
            session, include_personal=include_personal, token_budget=budget,
            task=task, project_path=project_path, use_llm=llm,
        ))
    finally:
        session.close()


@persona.command("export")
@click.option("-o", "--out", type=click.Path(), default=None,
              help="Write to a file instead of stdout.")
@click.option("--include-personal", is_flag=True,
              help="Include personal-realm knowledge (for your own private agents).")
@click.option("--budget", type=int, default=None,
              help="Token budget for the persona (default ~2000).")
@click.option("--no-redact", is_flag=True,
              help="Skip PII redaction (secrets are always redacted).")
@click.option("--task", default=None,
              help="Route principles + knowledge to this task (identity always kept).")
@click.option("--project", "project_path", default=None,
              help="Keep another project's still-unvalidated decisions/anti-patterns "
                   "out of 'How they work'/'What they know' (see the router's "
                   "stay-home rule). Defaults to unfiltered — global persona.")
@click.option("--llm", is_flag=True,
              help="Let a local model phrase the voice card (falls back to heuristics).")
def persona_export_cmd(out, include_personal, budget, no_redact, task, project_path, llm):
    """Export the persona as a self-contained priming document any agent can read."""
    from pathlib import Path

    from memee.engine.persona import build_persona
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    try:
        doc = build_persona(
            session, include_personal=include_personal, token_budget=budget,
            redact=not no_redact, task=task, project_path=project_path, use_llm=llm,
        )
    finally:
        session.close()

    if out:
        Path(out).write_text(doc, encoding="utf-8")
        click.echo(f"Persona written to {out} ({len(doc)} chars).")
    else:
        click.echo(doc)


# ── CMAM (Claude Managed Agents Memory) ──


@cli.group()
def cmam():
    """Sync Memee's canon to a Claude Managed Agents Memory store.

    Memee stays the intelligence layer (confidence, quality, routing, multi-model).
    CMAM is the Claude-native delivery mechanism: a filesystem-like mount at
    /mnt/memory/ that agents see via the memory tool.
    """


def _build_cmam_config(store_id, backend, local_root, api_base):
    """Resolve a CMAMConfig from CLI flags + settings + env."""
    import os as _os
    from memee.adapters.cmam import CMAMConfig

    cfg = CMAMConfig(
        store_id=store_id or settings.cmam_store_id,
        backend=backend or settings.cmam_backend,
        local_root=Path(local_root) if local_root else settings.cmam_local_root,
        api_base=api_base or settings.cmam_api_base,
        api_key=_os.environ.get("ANTHROPIC_API_KEY"),
        redact=settings.cmam_redact,
    )
    return cfg


@cmam.command("sync")
@click.option("--store-id", default=None, help="CMAM store id (default: MEMEE_CMAM_STORE_ID)")
@click.option("--backend", default=None, type=click.Choice(["fs", "api"]))
@click.option("--local-root", default=None, help="FS backend: output directory")
@click.option("--api-base", default=None, help="API backend: base URL override")
@click.option("--dry-run", is_flag=True, help="Show what would sync without writing")
def cmam_sync(store_id, backend, local_root, api_base, dry_run):
    """Push CANON memories + critical anti-patterns to a CMAM store."""
    from memee.adapters.cmam import sync_to_cmam
    from memee.storage.database import get_session, init_db

    cfg = _build_cmam_config(store_id, backend, local_root, api_base)
    init_db()
    session = get_session()

    try:
        result = sync_to_cmam(session, cfg, dry_run=dry_run)
    except ValueError as exc:
        # e.g. the api backend with no ANTHROPIC_API_KEY — a clean refusal, not
        # a raw traceback.
        raise click.ClickException(str(exc)) from exc

    click.echo(f"CMAM store: {cfg.store_id} ({cfg.backend})")
    if cfg.backend == "fs":
        root = cfg.local_root or (Path.home() / ".memee" / "cmam" / cfg.store_id)
        click.echo(f"Root: {root}")
    click.echo(f"Pushed:   {result.pushed}")
    click.echo(f"Updated:  {result.updated}")
    click.echo(f"Rejected: {len(result.rejected)}")
    click.echo(f"Store:    {result.store_count} memories, {result.store_bytes:,} bytes")
    if result.warnings:
        click.echo("\nWarnings:")
        for w in result.warnings:
            click.echo(f"  - {w}")
    if result.rejected:
        click.echo("\nRejected:")
        for r in result.rejected[:10]:
            click.echo(f"  - {r['path']}: {r['reason']}")
    if dry_run:
        click.echo("\n(dry run — no changes written)")


@cmam.command("status")
@click.option("--store-id", default=None)
@click.option("--backend", default=None, type=click.Choice(["fs", "api"]))
@click.option("--local-root", default=None)
@click.option("--api-base", default=None)
def cmam_status(store_id, backend, local_root, api_base):
    """Inspect a CMAM store: size, file count, limit headroom."""
    from memee.adapters.cmam import verify_store

    cfg = _build_cmam_config(store_id, backend, local_root, api_base)
    try:
        info = verify_store(cfg)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"Store:    {info['store_id']} ({info['backend']})")
    click.echo(f"Memories: {info['memories']} ({info['count_pct_of_limit']}% of 2000)")
    click.echo(f"Bytes:    {info['bytes']:,} ({info['bytes_pct_of_limit']}% of 100 MB)")
    if info['paths']:
        click.echo("\nPaths:")
        for p in info['paths'][:20]:
            click.echo(f"  {p}")
        if len(info['paths']) > 20:
            click.echo(f"  ... +{len(info['paths']) - 20} more")


# ── Pack format (.memee) ──


@cli.group()
def pack():
    """Build, install, verify ``.memee`` knowledge packs.

    A ``.memee`` pack is a portable, optionally-signed bundle of validated
    memories. See ``docs/pack-format.md`` for the full spec.
    """


def _resolve_signing_key(key_arg: str | None) -> bytes | None:
    """Locate a private signing key.

    Order: explicit ``--key`` arg → ``MEMEE_PACK_KEY`` env var → none.
    Returns the PEM bytes or ``None`` if no key is configured.
    """
    import os as _os

    candidate = key_arg or _os.environ.get("MEMEE_PACK_KEY")
    if not candidate:
        return None
    p = Path(candidate)
    if not p.exists():
        raise click.ClickException(f"signing key not found: {p}")
    return p.read_bytes()


@pack.command("export")
@click.option("--name", default=None, help="Pack name (default: parent dir basename)")
@click.option("--pack-version", "version", default="0.1.0", help="Pack version (semver)")
@click.option("--title", default=None, help="Pack title (default: derived from name)")
@click.option("--description", default="", help="Pack description")
@click.option("--author", default="", help="Pack author")
@click.option("--license", "license_", default="MIT", help="SPDX licence id")
@click.option("--confidence-cap", default=0.6, type=float,
              help="Cap imported confidences at this value")
@click.option("--stack", default="", help="Comma-separated stack tags")
@click.option("--canon-only", is_flag=True,
              help="Only export memories at maturity=canon (else canon+validated)")
@click.option("--out", "out_path", default=None,
              help="Output file (default: <name>.memee in cwd; '-' for stdout)")
@click.option("--key", "key_path", default=None,
              help="Path to ed25519 private key (PEM). Falls back to MEMEE_PACK_KEY.")
def pack_export(
    name, version, title, description, author, license_,
    confidence_cap, stack, canon_only, out_path, key_path,
):
    """Export validated/canon memories as a ``.memee`` pack."""
    from memee.engine.packs import export_pack, export_pack_to_stream
    from memee.storage.database import get_session, init_db

    if not name:
        name = Path.cwd().name
    if not title:
        title = f"{name} canon"
    stack_list = [s.strip() for s in stack.split(",") if s.strip()] if stack else []

    private_key = _resolve_signing_key(key_path)

    engine = init_db()
    session = get_session(engine)

    if out_path == "-":
        # Streaming to stdout — emit no human-readable line, only the bytes.
        result = export_pack_to_stream(
            session,
            name=name, version=version, title=title,
            stream=sys.stdout.buffer,
            description=description,
            confidence_cap=confidence_cap,
            stack=stack_list,
            canon_only=canon_only,
            private_key_pem=private_key,
        )
        click.echo(
            f"pack exported: <stdout> ({result.memories} memories, "
            f"signed={'Y' if result.signed else 'N'})",
            err=True,
        )
        return

    result = export_pack(
        session,
        name=name, version=version, title=title,
        out=out_path,
        description=description,
        author=author,
        license=license_,
        confidence_cap=confidence_cap,
        stack=stack_list,
        canon_only=canon_only,
        private_key_pem=private_key,
    )
    size_kb = max(1, result.size_bytes // 1024)
    click.echo(
        f"pack exported: {result.out_path} ({result.memories} memories, "
        f"signed={'Y' if result.signed else 'N'}, size={size_kb} KB)"
    )


@pack.command("install")
@click.argument("source", required=False)
@click.option("--from-url", "from_url", default=None,
              help="HTTPS URL of a .memee pack to download and install")
@click.option("--unsigned", is_flag=True,
              help="Allow installing an unsigned or invalidly-signed pack")
@click.option("--upgrade", is_flag=True,
              help="If a different version of this pack is installed, install alongside")
def pack_install(source, from_url, unsigned, upgrade):
    """Install a ``.memee`` pack into the local DB.

    ``SOURCE`` accepts either a local file path or a bundled seed-pack name
    (``agent-discipline``, ``python-web``, …). Names are resolved against
    the seed packs shipped inside the wheel.
    """
    from memee.engine.packs import install_pack, list_seed_packs, resolve_seed_pack
    from memee.storage.database import get_session, init_db

    if not source and not from_url:
        raise click.UsageError("provide a FILE argument or --from-url URL")
    if source and from_url:
        raise click.UsageError("FILE and --from-url are mutually exclusive")

    target = from_url or source
    pack_filename = Path(source).name if source else None

    # Bare-name resolution: when SOURCE is neither an existing file path
    # nor a URL, treat it as a seed-pack name and look it up in the bundle.
    # Falls back to the original error path when the name is unknown so the
    # user still sees a helpful message instead of "file not found".
    if source and not from_url:
        looks_like_path = "/" in source or source.endswith(".memee")
        is_existing_file = Path(source).is_file()
        if not looks_like_path and not is_existing_file:
            seed_path = resolve_seed_pack(source)
            if seed_path is not None:
                target = str(seed_path)
                pack_filename = seed_path.name
            else:
                names = list_seed_packs()
                hint = (
                    f"available seed packs: {', '.join(names)}"
                    if names else
                    "no seed packs are bundled in this install"
                )
                raise click.ClickException(
                    f"unknown seed pack '{source}'. {hint}. "
                    f"To install from a file, pass a path; to install from a URL, "
                    f"use --from-url."
                )

    engine = init_db()
    session = get_session(engine)

    try:
        result = install_pack(
            session,
            target,
            allow_unsigned=unsigned,
            overwrite_version=upgrade,
            pack_filename=pack_filename,
            # v2.4.18: remote (URL) installs go through the strict trust
            # policy — unsigned or untrusted-key packs require explicit
            # --unsigned. Local files keep the legacy warn-and-install
            # flow so bundled seed packs still work without ceremony.
            source_kind="remote" if from_url else "local",
        )
    except ValueError as e:
        raise click.ClickException(str(e))
    except FileNotFoundError as e:
        raise click.ClickException(str(e))

    if not result.signed and not unsigned:
        # Reachable when allow_unsigned was True due to nothing being signed
        # — never warn unless the pack actually claimed a sig.
        pass

    if result.no_op:
        click.echo(
            f"pack already installed: {result.name} v{result.version} (no-op)"
        )
        return

    from memee.engine.packs import _is_bundled_seed

    bundled = _is_bundled_seed(target)
    if not result.signed and not bundled:
        click.secho(
            f"WARNING: pack {result.name} v{result.version} is unsigned. "
            f"Trust depends on where you got it.",
            fg="yellow",
        )

    click.echo(
        f"pack installed: {result.name} v{result.version} "
        f"(imported={result.imported}, merged={result.merged}, "
        f"skipped={result.skipped}, "
        f"{'ships with Memee' if bundled else 'signed=' + ('Y' if result.signed else 'N')})"
    )
    if result.rejected:
        click.echo(f"  {result.rejected} rows rejected by quality gate")


@pack.command("list")
def pack_list():
    """List installed packs, and the ones that ship with Memee."""
    from memee.engine.packs import list_installed, list_seed_packs

    rows = list_installed()
    have = {r.get("name") for r in rows}
    available = [n for n in list_seed_packs() if n not in have]
    hint = (
        f"Ships with Memee: {', '.join(available)}\n"
        f"Install one:      memee pack install {available[0]}"
        if available else ""
    )
    if not rows:
        click.echo("No packs installed.")
        if hint:
            click.echo(hint)
        return

    click.echo(f"{'NAME':<24s} {'VERSION':<10s} {'INSTALLED':<26s} {'SIGNED':<7s} COUNT")
    click.echo("-" * 80)
    for r in rows:
        installed = (r.get("installed_at") or "")[:19].replace("T", " ")
        signed = "Y" if r.get("signed") else "N"
        count = int(r.get("imported", 0)) + int(r.get("merged", 0))
        click.echo(
            f"{(r.get('name') or '')[:24]:<24s} "
            f"{(r.get('version') or '')[:10]:<10s} "
            f"{installed:<26s} {signed:<7s} {count}"
        )
    if hint:
        click.echo("\n" + hint)


@pack.command("verify")
@click.argument("source")
def pack_verify(source):
    """Verify a ``.memee`` pack's signature without installing.

    Exit 0 on a valid signature OR an unsigned pack with no signature claim.
    Exit 1 on tamper, signature mismatch, or unverifiable claim.
    """
    from memee.engine.packs import verify_file

    try:
        result = verify_file(source)
    except (FileNotFoundError, ValueError) as e:
        raise click.ClickException(str(e))

    click.echo(f"pack: {result.name} v{result.version}")
    click.echo(f"  memories: {result.memories}")
    if result.counts:
        click.echo(f"  manifest counts: {dict(result.counts)}")
    click.echo(f"  signed: {'Y' if result.signed else 'N'}")
    click.echo(f"  signature: {result.reason}")

    if not result.valid:
        sys.exit(1)


# ── Retrieval feedback ──


@cli.command()
@click.argument("event_id")
@click.argument("memory_id")
@click.option(
    "--position", "-p", default=-1, type=int,
    help="0-based rank the memory had in the results (-1 = unknown)",
)
def feedback(event_id, memory_id, position):
    """Mark which memory was actually used from a prior search.

    EVENT_ID is the ``query_event_id`` printed by ``memee search`` (or
    returned by the MCP ``memory_search`` tool). MEMORY_ID is the memory you
    ended up using. Memee uses this signal to compute hit@1 / hit@3
    retrieval health metrics (surfaced via ``/api/v1/retrieval``).
    """
    from memee.engine.telemetry import mark_event_accepted
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)
    pos = None if position < 0 else position
    ok = mark_event_accepted(session, event_id, memory_id, position=pos)
    if ok:
        click.echo(
            f"Recorded: event {event_id[:8]}... -> memory {memory_id[:8]}..."
            + (f" (position {pos})" if pos is not None else "")
        )
    else:
        click.echo(f"Event {event_id[:8]}... not found or write failed", err=True)


# ── Calibration (R12 P1) ──


@cli.group()
def calibration():
    """Confidence calibration tools."""
    pass


@calibration.command("eval")
def calibration_eval():
    """Run the synthetic calibration harness and print Brier / ECE / MCE."""
    import subprocess

    result = subprocess.run(
        [sys.executable, "-m", "tests.calibration_eval"],
        cwd=str(Path(__file__).resolve().parents[2]),
    )
    sys.exit(result.returncode)


@calibration.command("status")
def calibration_status():
    """Show whether calibration is enabled and which curves are loaded."""
    from memee.engine.calibration import is_enabled, load_curves
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)
    enabled = is_enabled()
    registry = load_curves(session)
    click.echo(f"MEMEE_CALIBRATED_CONFIDENCE: {'on' if enabled else 'off'}")
    if registry is None:
        click.echo("No calibration curves loaded.")
        click.echo("Run `memee calibration fit` to fit + persist.")
        return
    click.echo(f"Global curve: {registry.global_curve.n_train} training points")
    click.echo(f"Per-slice curves: {len(registry.by_slice)}")
    for key, curve in sorted(registry.by_slice.items()):
        click.echo(f"  {key}: {curve.n_train} points, {len(curve.xs)} breakpoints")


@calibration.command("fit")
def calibration_fit():
    """Fit isotonic curves from MemoryValidation history and persist."""
    from memee.engine.calibration import fit_curves, save_curves
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Memory, MemoryValidation

    engine = init_db()
    session = get_session(engine)

    # Build training records: every MemoryValidation row becomes a sample
    # whose ``prediction`` is the memory's confidence at the time of the
    # validation (we approximate with current confidence — full fidelity
    # would require historical snapshots which we don't yet log).
    rows = (
        session.query(MemoryValidation, Memory)
        .join(Memory, Memory.id == MemoryValidation.memory_id)
        .all()
    )
    if not rows:
        click.echo("No MemoryValidation rows yet — record some validations first.")
        return
    records = []
    for v, m in rows:
        records.append(
            {
                "prediction": float(m.confidence_score or 0.0),
                "outcome": 1 if v.validated else 0,
                "memory_type": m.type,
                "scope": m.scope,
                "source_type": m.source_type,
            }
        )
    registry = fit_curves(records)
    save_curves(session, registry)
    click.echo(
        f"Fit + saved: global={registry.global_curve.n_train} points, "
        f"slices={len(registry.by_slice)}"
    )


# ── Dashboard — REMOVED in v2.0.0 ──
# The web dashboard at port 7878 was deleted. Memee's pitch ends with
# "no dashboards, no copilots, no magic." The CLI is the human surface;
# agents talk to Memee via MCP. The JSON ``memee.api`` app still exists
# (under the optional ``[api]`` extra) for integrations.


# ── Helpers ──


def _find_memory(session, memory_id: str):
    """Find memory by full or partial ID."""
    from memee.storage.models import Memory

    memory = session.get(Memory, memory_id)
    if memory:
        return memory

    # Partial ID match
    results = (
        session.query(Memory).filter(Memory.id.like(f"{memory_id}%")).all()
    )
    if len(results) == 1:
        return results[0]
    return None


def _link_memory_to_project(session, memory, project_path: str):
    """Link a memory to a project by path."""
    from memee.storage.models import ProjectMemory
    from memee.storage.projects import project_at, resolve_project

    proj = project_at(session, str(Path(project_path).resolve())) or resolve_project(
        session, project_path)
    if proj is None:
        click.echo(f"  {project_path} is no project folder, so this was saved without a "
                   "project.", err=True)
    else:
        pm = ProjectMemory(project_id=proj.id, memory_id=memory.id)
        session.add(pm)
        from memee.team import recorded_in

        recorded_in(memory, proj.id)


def _get_project_by_path(session, project_path: str):
    """Look up a Project by absolute path. Returns ``None`` when not registered.

    v2.4.16 rename. The previous name (``_get_or_create_project``) lied —
    nothing ever got created, so callers that did ``proj.id`` after this
    blew up with ``AttributeError: 'NoneType' object has no attribute 'id'``
    for any unregistered path. The contract is now declared by the name:
    you get the row or you get None, and the caller surfaces a clean
    error to the user.
    """
    from memee.storage.projects import project_at

    return project_at(session, str(Path(project_path).resolve()))



@cli.command("why")
@click.argument("snippet", required=False, default="")
@click.option(
    "--file", "-f", "file_path", default="",
    help="Read snippet from a file instead of the positional argument.",
)
@click.option(
    "--stdin", "use_stdin", is_flag=True,
    help="Read snippet from stdin (e.g. `git diff | memee why --stdin`).",
)
@click.option(
    "--limit", "-n", default=3, type=int,
    help="Top N canon entries to surface (default: 3).",
)
@click.option(
    "--format", "fmt",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Output format. JSON is for tooling; text is the screenshotable view.",
)
def why_cmd(snippet, file_path, use_stdin, limit, fmt):
    """Explain a snippet against canon: which lesson would have prevented it.

    Pass code or a free-form question as the positional argument, or
    pipe a diff via ``--stdin``, or read from a file via ``--file``.
    Returns the canon entries (anti-patterns + lessons) that match —
    formatted as one screenshotable block per hit.
    """
    import json as _json
    import sys as _sys

    from memee.engine.citations import cite_token, explain
    from memee.storage.database import get_session, init_db

    # Resolve input: CLI arg > --file > --stdin (in that priority).
    text_in = snippet or ""
    if not text_in and file_path:
        try:
            text_in = Path(file_path).read_text(encoding="utf-8")
        except OSError as e:
            click.echo(f"memee why: cannot read {file_path}: {e}", err=True)
            return
    if not text_in and use_stdin:
        text_in = _sys.stdin.read()

    if not text_in.strip():
        click.echo(
            "memee why: pass a snippet, --file <path>, or --stdin", err=True
        )
        return

    engine = init_db()
    session = get_session(engine)

    hits = explain(session, text_in, limit=limit)

    if fmt == "json":
        payload = []
        for h in hits:
            m = h["memory"]
            ap = m.anti_pattern
            payload.append({
                "id": m.id,
                "cite": cite_token(m.id),
                "title": m.title,
                "type": m.type,
                "maturity": m.maturity,
                "confidence": m.confidence_score,
                "severity": ap.severity if ap else None,
                "trigger": ap.trigger if ap else None,
                "consequence": ap.consequence if ap else None,
                "alternative": ap.alternative if ap else None,
                "score": h.get("score", 0.0),
            })
        click.echo(_json.dumps({"hits": payload}, indent=2))
        return

    if not hits:
        click.echo(
            "no canon hit. either you're safe, or this is a new lesson — "
            "record it with: memee record …"
        )
        return

    for i, h in enumerate(hits):
        m = h["memory"]
        ap = m.anti_pattern
        cite = cite_token(m.id)
        conf = f"conf={m.confidence_score:.2f}"
        click.echo(
            f"{cite}   {m.title}          ({m.maturity}, {conf})"
        )
        if ap:
            if ap.trigger:
                click.echo(f"                 Trigger: {ap.trigger}")
            if ap.consequence:
                click.echo(f"                 Consequence: {ap.consequence}")
            if ap.alternative:
                click.echo(f"                 Alternative: {ap.alternative}")
            click.echo(f"                 Severity: {ap.severity}")
        else:
            # Lesson rendering — show the body directly.
            body = (m.content or "").strip()
            if body and body != m.title:
                # Take the first ~3 short lines so the screenshot fits.
                for line in body.splitlines()[:3]:
                    click.echo(f"                 {line}")
        if i < len(hits) - 1:
            click.echo("")


@cli.command("show")
@click.argument("hash_or_id")
@click.option(
    "--format", "fmt",
    type=click.Choice(["text", "json"]),
    default="text",
)
@click.option(
    "--no-lineage", is_flag=True,
    help="Skip the lineage trail; print body + metadata only.",
)
def show_cmd(hash_or_id, fmt, no_lineage):
    """Print a memory's full body, metadata, and lineage.

    The counterpart to the briefing's ``[mem:abc12345]`` handles: a
    bullet shows the title and a ~200-char excerpt, this shows what the
    excerpt was cut from. ``memee cite`` answers where a claim came
    from; ``memee show`` answers what it actually says.

    Accepts an 8-char short hash, a dashed UUID prefix, or a full UUID.
    """
    import json as _json

    from memee.engine.citations import describe, resolve
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())

    memory = resolve(session, hash_or_id)
    if memory is None:
        click.echo(
            f"memee show: no unique memory matches '{hash_or_id}' "
            "(unknown or ambiguous prefix)",
            err=True,
        )
        sys.exit(1)
        return

    payload = describe(session, memory)
    if no_lineage:
        payload.pop("lineage", None)

    if fmt == "json":
        click.echo(_json.dumps(payload, indent=2))
        return

    click.echo(f"{payload['cite']}   {payload['title']}")

    meta = [f"Type: {payload['type']}"]
    ap = payload.get("anti_pattern")
    if ap:
        meta.append(f"severity={ap['severity']}")
    meta.append(f"maturity={payload['maturity']}")
    meta.append(f"conf={(payload['confidence'] or 0.0):.2f}")
    if payload["is_authoritative"]:
        meta.append("pinned")
    click.echo(", ".join(meta))

    counts = (
        f"Evidence: {payload['validation_count']} validations, "
        f"{payload['invalidation_count']} invalidations, "
        f"{payload['application_count']} applications, "
        f"{payload['project_count']} projects"
    )
    click.echo(counts)

    if payload["tags"]:
        click.echo(f"Tags: {', '.join(payload['tags'])}")
    if payload["projects"]:
        click.echo(f"Projects: {', '.join(payload['projects'])}")

    prov = []
    if payload["source_agent"]:
        prov.append(payload["source_agent"])
    if payload["source_model"]:
        prov.append(payload["source_model"])
    if payload["source_type"]:
        prov.append(f"source={payload['source_type']}")
    if payload["created_at"]:
        prov.append(f"recorded {payload['created_at'][:10]}")
    if prov:
        click.echo(f"Provenance: {' · '.join(prov)}")

    click.echo("")
    click.echo(payload["content"])

    if payload.get("summary"):
        click.echo("")
        click.echo("Summary:")
        click.echo(f"  {payload['summary']}")

    # ``antipattern_record`` writes trigger/consequence into the body as
    # well as the child row, and most seed packs ship that shape — print
    # the structured block only when it adds something the body didn't.
    body = payload["content"] or ""
    if ap and not (ap["trigger"] and ap["trigger"] in body):
        click.echo("")
        click.echo("Anti-pattern:")
        click.echo(f"  Trigger:     {ap['trigger']}")
        click.echo(f"  Consequence: {ap['consequence']}")
        if ap["alternative"]:
            click.echo(f"  Instead:     {ap['alternative']}")

    dec = payload.get("decision")
    if dec:
        click.echo("")
        click.echo("Decision:")
        click.echo(f"  Chosen: {dec['chosen']}")
        for alt in dec["alternatives"]:
            name = alt.get("name", "?") if isinstance(alt, dict) else str(alt)
            why = alt.get("reason_rejected", "") if isinstance(alt, dict) else ""
            click.echo(f"  Rejected: {name}{f' — {why}' if why else ''}")

    lin = payload.get("lineage") or []
    if lin:
        click.echo("")
        click.echo("Lineage:")
        for entry in lin:
            ts = entry.get("ts", "")[:10]
            note_txt = entry.get("note", "") or entry.get("kind", "?")
            click.echo(f"  {ts}  {note_txt}")

    if payload["source_url"]:
        click.echo("")
        click.echo("Source:")
        click.echo(f"  {payload['source_url']}")


@cli.command("cite")
@click.argument("hash_or_id")
@click.option(
    "--confirm", is_flag=True,
    help="Mark the citation as applied: bump application_count and append "
         "an evidence_chain entry of kind 'citation'.",
)
@click.option(
    "--note", default="",
    help="Optional note attached to the citation evidence entry.",
)
@click.option(
    "--format", "fmt",
    type=click.Choice(["text", "json"]),
    default="text",
)
def cite_cmd(hash_or_id, confirm, note, fmt):
    """Resolve a `[mem:abc12345]` citation to its full lineage.

    Accepts an 8-char short hash, a dashed UUID prefix, or the full
    UUID. Use ``--confirm`` to record that the agent actually applied
    this memory (a soft validation, see docs).
    """
    import json as _json

    from memee.engine.citations import (
        cite_token,
        confirm_citation,
        lineage,
        resolve,
    )
    from memee.storage.database import get_session, init_db

    engine = init_db()
    session = get_session(engine)

    memory = resolve(session, hash_or_id)
    if memory is None:
        click.echo(
            f"memee cite: no unique memory matches '{hash_or_id}' "
            "(unknown or ambiguous prefix)",
            err=True,
        )
        sys.exit(1)
        return

    confirm_result = None
    if confirm:
        confirm_result = confirm_citation(session, memory, note=note)
        # Re-fetch the lineage AFTER the confirm so the new entry shows up.

    lin = lineage(session, memory)

    if fmt == "json":
        ap = memory.anti_pattern
        payload = {
            "id": memory.id,
            "cite": cite_token(memory.id),
            "title": memory.title,
            "type": memory.type,
            "maturity": memory.maturity,
            "confidence": memory.confidence_score,
            "severity": ap.severity if ap else None,
            "source_url": memory.source_url,
            "lineage": lin,
        }
        if confirm_result is not None:
            payload["confirmed"] = confirm_result
        click.echo(_json.dumps(payload, indent=2))
        return

    cite = cite_token(memory.id)
    click.echo(f"{cite}   {memory.title}")
    parts = [f"Type: {memory.type}"]
    ap = memory.anti_pattern
    if ap:
        parts.append(f"severity={ap.severity}")
    parts.append(f"maturity={memory.maturity}")
    parts.append(f"conf={memory.confidence_score:.2f}")
    click.echo(", ".join(parts))
    click.echo("")
    if lin:
        click.echo("Lineage:")
        for entry in lin:
            ts = entry.get("ts", "")[:10]  # YYYY-MM-DD
            kind = entry.get("kind", "?")
            note_txt = entry.get("note", "")
            click.echo(f"  {ts}  {note_txt}" if note_txt else f"  {ts}  {kind}")
        click.echo("")
    if memory.source_url:
        click.echo("Source:")
        click.echo(f"  {memory.source_url}")
    if confirm_result is not None:
        click.echo("")
        before = confirm_result.get("confidence_before")
        after = confirm_result.get("confidence_after")
        delta = ""
        if before is not None and after is not None:
            delta = f" · confidence {before:.2f} → {after:.2f}"
        click.echo(
            f"Confirmed citation — application_count is now "
            f"{confirm_result['application_count']} "
            f"(maturity: {confirm_result.get('maturity', '?')}){delta}"
        )


# ── Context store (v2.4.20 — plan 2.2) ──────────────────────────────────


@cli.group()
def context():
    """Read the work in progress that sessions parked for each other.

    A context is not a memory: no confidence, no maturity, no quality
    gate. It is the handoff an interrupted task leaves behind — what was
    being attempted, what already works, what is next — and the router
    lists open ones as pointers at the top of every briefing.

    Agents write contexts through the ``context_write`` MCP tool; this
    group is the human side: see what is open, read one, close it out.
    """


def _db_session():
    """Open a session against the configured DB, initialising it first."""
    from memee.storage.database import get_session, init_db

    return get_session(init_db())


def _context_row(blob, index: int | None = None) -> str:
    from memee.engine.context_store import age_label, ctx_token

    prefix = f"{index}. " if index is not None else ""
    age = age_label(blob.updated_at or blob.created_at)
    if blob.status == "open":
        flag = ""
    elif blob.resolved_reason:
        flag = f" [{blob.status}: {blob.resolved_reason}]"
    else:
        flag = f" [{blob.status}]"
    return f"  {prefix}{ctx_token(blob.id)}  {blob.title}{flag} — {age}"


@context.command("list")
@click.option("--project", "-p", default="", help="Project path or name to filter by")
@click.option(
    "--status", default="open",
    type=click.Choice(["open", "resolved", "all"]),
    help="Which contexts to list. Default: open only.",
)
@click.option("--limit", "-n", default=20, help="Max contexts to list")
def context_list_cmd(project, status, limit):
    """List parked contexts, newest first."""
    from memee.engine.context_store import list_contexts

    session = _db_session()
    blobs = list_contexts(
        session,
        project=project or None,
        status=None if status == "all" else status,
        limit=limit,
    )
    if not blobs:
        label = "contexts" if status == "all" else f"{status} contexts"
        scope = f" for {project}" if project else ""
        click.echo(f"No {label}{scope}.")
        return

    click.echo(f"{len(blobs)} context(s):")
    for i, blob in enumerate(blobs, 1):
        click.echo(_context_row(blob, i))
        if blob.project:
            click.echo(f"       project: {blob.project}")
    click.echo("")
    click.echo("  memee context show <handle>     read one")
    click.echo("  memee context resolve <handle>  mark it done")


@context.command("show")
@click.argument("handle")
@click.option(
    "--format", "fmt", type=click.Choice(["text", "json"]), default="text",
)
def context_show_cmd(handle, fmt):
    """Print one context in full: body, project, session, age.

    Accepts a ``[ctx:abcd1234]`` handle, a short id, an id prefix, or the
    full id.
    """
    import json as _json

    from memee.engine.context_store import ctx_token, describe, resolve_context

    session = _db_session()
    blob = resolve_context(session, handle)
    if blob is None:
        click.echo(
            f"memee context show: no unique context matches '{handle}' "
            "(unknown or ambiguous handle)",
            err=True,
        )
        sys.exit(1)
        return

    payload = describe(blob)
    if fmt == "json":
        click.echo(_json.dumps(payload, indent=2))
        return

    click.echo(f"{ctx_token(blob.id)}   {blob.title}")
    meta = [f"status={blob.status}", payload["age"]]
    if blob.project:
        meta.append(f"project={blob.project}")
    if blob.source_agent:
        meta.append(f"by {blob.source_agent}")
    if blob.session_id:
        meta.append(f"session={blob.session_id[:12]}")
    if blob.resolved_reason:
        meta.append(blob.resolved_reason)
    click.echo(", ".join(meta))
    click.echo("")
    click.echo(blob.content)


@context.command("resolve")
@click.argument("handle")
def context_resolve_cmd(handle):
    """Mark a context resolved — the work landed.

    The body is kept and stays readable with ``memee context show``; it
    just stops taking up room in briefings.
    """
    from memee.engine.context_store import ctx_token, mark_resolved, resolve_context

    session = _db_session()
    blob = resolve_context(session, handle)
    if blob is None:
        click.echo(
            f"memee context resolve: no unique context matches '{handle}' "
            "(unknown or ambiguous handle)",
            err=True,
        )
        sys.exit(1)
        return

    if blob.status == "resolved":
        click.echo(f"Already resolved: {blob.title}")
        return

    mark_resolved(session, blob)
    click.echo(f"Resolved {ctx_token(blob.id)}  {blob.title}")


def _parse_context_age(raw: str) -> float:
    """``14d`` / ``336h`` / ``2w`` / a bare number (days) → days (float)."""
    text = (raw or "").strip().lower()
    if not text:
        raise click.BadParameter("age cannot be empty")
    try:
        if text.endswith("d"):
            return float(text[:-1])
        if text.endswith("h"):
            return float(text[:-1]) / 24.0
        if text.endswith("w"):
            return float(text[:-1]) * 7.0
        return float(text)
    except ValueError:
        raise click.BadParameter(f"invalid age: {raw!r} (try 14d, 336h, 2w)")


@context.command("prune")
@click.option(
    "--older-than", default="14d", show_default=True,
    help="Age threshold for the age-out pass (e.g. 14d, 336h, 2w).",
)
@click.option("--project", "-p", default="", help="Limit to one project.")
@click.option(
    "--apply", "apply_", is_flag=True,
    help="Actually resolve the blobs. Without it: dry run, nothing changes.",
)
def context_prune_cmd(older_than, project, apply_):
    """Bulk-resolve stale and superseded open contexts.

    Two passes: thread consolidation (an older blob in the same thread
    as a newer one is marked "superseded by [ctx:...]") and age-out (an
    open blob older than --older-than is marked "aged out"). Dry run by
    default — pass --apply to actually change the database.
    """
    from memee.engine.context_store import prune_contexts

    days = _parse_context_age(older_than)
    session = _db_session()
    result = prune_contexts(
        session, older_than_days=days, project=project or None, dry_run=not apply_,
    )
    mode = "DRY RUN" if result["dry_run"] else "APPLIED"
    click.echo(
        f"[{mode}] scanned {result['scanned']} open context(s): "
        f"{result['superseded']} superseded, {result['aged_out']} aged out "
        f"(older than {days:g}d)."
    )
    if result["dry_run"] and (result["superseded"] or result["aged_out"]):
        click.echo("Re-run with --apply to make this permanent.")


# ── Audit trail (v2.4.20 — plan 2.3) ────────────────────────────────────


def _parse_since(raw: str):
    """``7d`` / ``12h`` / ``30`` (days) / ``2026-08-01`` → aware datetime."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    text = (raw or "").strip().lower()
    if not text:
        return None
    now = _dt.now(_tz.utc)
    try:
        if text.endswith("d"):
            return now - _td(days=float(text[:-1]))
        if text.endswith("h"):
            return now - _td(hours=float(text[:-1]))
        return now - _td(days=float(text))
    except ValueError:
        pass
    try:
        parsed = _dt.fromisoformat(text)
    except ValueError:
        raise click.ClickException(
            f"--since: cannot read {raw!r}. Use 7d, 12h, 30 (days), "
            "or an ISO date like 2026-08-01."
        )
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_tz.utc)


@cli.command("audit")
@click.option("--csv", "as_csv", is_flag=True, help="Emit CSV on stdout instead of a table")
@click.option(
    "--since", default="",
    help="Only events newer than this: 7d, 12h, 30 (days), or 2026-08-01.",
)
@click.option(
    "--memory", "memory_ref", default="",
    help="Only events for this memory (hash, id prefix, or full id). "
         "Purged memories are matched by id — the tombstone outlives the row.",
)
@click.option("--action", default="", help="Only this action (record, validate, deprecate, delete…)")
@click.option("--limit", "-n", default=50, help="Max events to show")
def audit_cmd(as_csv, since, memory_ref, action, limit):
    """Show the audit trail: who wrote, changed, or deleted what.

    Confidence history says how sure Memee is about a memory. This says
    who acted on it — the question a compliance review asks first. One
    row per write that matters, append-only, never rewritten.

    Content is never stored here; ``before_hash`` / ``after_hash`` are
    sha256 of the body, which is what makes a ``forget --purge``
    tombstone provable without keeping the thing that was purged.
    """
    import csv as _csv

    from memee.engine.citations import resolve, short_hash
    from memee.storage.audit import recent_events

    session = _db_session()

    memory_ids = None
    if memory_ref:
        ref = memory_ref.strip()
        found = resolve(session, ref)
        # A purged memory no longer resolves — fall back to matching the
        # raw reference so the tombstone is still findable.
        memory_ids = {found.id} if found is not None else {ref}
        if found is None:
            from memee.storage.models import AuditEvent

            memory_ids |= {
                row[0]
                for row in session.query(AuditEvent.memory_id)
                .filter(AuditEvent.memory_id.like(f"{ref}%"))
                .distinct()
                .all()
                if row[0]
            }

    events = recent_events(
        session,
        since=_parse_since(since),
        memory_ids=memory_ids,
        action=action.strip(),
        limit=max(1, limit),
    )

    if as_csv:
        writer = _csv.writer(sys.stdout)
        writer.writerow([
            "ts", "action", "actor_agent", "actor_session", "client",
            "memory_id", "before_hash", "after_hash",
        ])
        for e in events:
            writer.writerow([
                e.ts.isoformat() if e.ts else "",
                e.action,
                e.actor_agent or "",
                e.actor_session or "",
                e.client or "",
                e.memory_id or "",
                e.before_hash or "",
                e.after_hash or "",
            ])
        return

    if not events:
        click.echo("No audit events match.")
        return

    click.echo(f"{len(events)} event(s), newest first:")
    for e in events:
        ts = e.ts.isoformat(sep=" ", timespec="seconds") if e.ts else "?"
        mem = f"mem:{short_hash(e.memory_id)}" if e.memory_id else "—"
        actor = e.actor_agent or "unknown"
        if e.client and e.client != actor:
            actor = f"{actor} via {e.client}"
        click.echo(f"  {ts}  {e.action:<15} {mem:<14} {actor}")
        digests = []
        if e.before_hash:
            digests.append(f"before {e.before_hash[:12]}")
        if e.after_hash:
            digests.append(f"after {e.after_hash[:12]}")
        if digests:
            click.echo(f"       {' · '.join(digests)}")


# ── Import historical memory (docs/import-history.md) ────────────────────


@cli.command("import")
@click.argument(
    "source",
    type=click.Choice(["chatgpt", "claude", "claude-code", "generic", "json"]),
)
@click.argument("path", required=False)
@click.option(
    "--commit/--dry-run", default=False,
    help="Write the import (default: dry-run, which only counts). Committed "
         "memories go to the staging pen unless --active is set.",
)
@click.option(
    "--active", is_flag=True,
    help="Skip staging — write imported memories straight into the live "
         "knowledge base. Only when you trust the source.",
)
@click.option(
    "--since", default="",
    help="Only conversations newer than this: 7d, 12h, 30 (days), or a date.",
)
@click.option("--limit", type=int, default=None, help="Import at most N conversations.")
@click.option(
    "--project", "-p", default="",
    help="Attribute the imported memories/episodes to this project.",
)
@click.option(
    "--llm", "use_llm", is_flag=True,
    help="Condense each relevant conversation with a local LLM (oMLX/Ornith) "
         "into decisions/facts/lessons, instead of regex heuristics. Endpoint "
         "and model come from MEMEE_LLM_* (defaults to a local oMLX server).",
)
@click.option(
    "--min-project", type=int, default=None,
    help="An entity must recur in at least N conversations to count as a "
         "project (default: MEMEE_IMPORT_MIN_PROJECT=3). ChatGPT only — Claude "
         "exports carry explicit projects.",
)
@click.option(
    "--projects-only", is_flag=True,
    help="Detect/create projects and print them, then stop — a preview of "
         "what the import found, extracting nothing.",
)
@click.option(
    "--cluster", is_flag=True,
    help="Tier 1 importance: embed each conversation with Memee's own local "
         "model and group them by similarity. Big recurring clusters are real "
         "topics; singletons are one-off noise. No LLM needed. Falls back to "
         "frequency detection if the embedding model isn't available.",
)
@click.option(
    "--consolidate/--no-consolidate", default=True,
    help="After a --cluster import, run a brain-like reduction pass (dream "
         "connect + dedup + lifecycle decay) over the store. Default: on.",
)
@click.option(
    "--keep-noise", is_flag=True,
    help="Keep one-off (noise) conversations as low-confidence, short-half-life "
         "memories instead of dropping them; lifecycle decay ages them out.",
)
@click.option(
    "--granular", is_flag=True,
    help="Legacy mode: one episode per conversation instead of one "
         "consolidated memory per cluster. Disables smart consolidation.",
)
@click.option(
    "--group-by", "group_by",
    type=click.Choice(["auto", "project", "cluster"]), default="auto",
    show_default=True,
    help="How to consolidate. 'project': one memory per DETECTED PROJECT "
         "(Contoso, NTL…) — clean on ChatGPT, no embeddings needed. 'cluster': "
         "one memory per embedding cluster. 'auto': per-project when detected "
         "projects cover enough of the relevant conversations, else per-cluster. "
         "Consolidation runs with --cluster, --group-by project, or "
         "--group-by cluster.",
)
@click.option(
    "--match-known/--no-match-known", "match_known", default=None,
    help="Known-project whitelist: keep only conversations whose entity matches "
         "a project ALREADY in the brain (seeded by a prior Claude import), and "
         "never mint a Project for an unknown one. Auto-on for group-by-project "
         "import once the brain holds "
         "MEMEE_IMPORT_MATCH_KNOWN_MIN_PROJECTS (3) projects; a clean brain "
         "stays off. Overrides the auto decision.",
)
@click.option(
    "--known-only", is_flag=True,
    help="Force the known-project whitelist on (alias for --match-known). Use "
         "when the brain already carries your real project list and you want "
         "ChatGPT history folded strictly onto it.",
)
@click.option(
    "--judge/--no-judge", "llm_judge", default=None,
    help="With --llm, let an LLM judge read each embedding cluster and decide "
         "whether it's a coherent important theme and what to call it — a "
         "domain-agnostic name (case, patient, client, matter…) that works for "
         "any field, not just marketing. Default: on (MEMEE_IMPORT_LLM_JUDGE). "
         "No effect without --llm.",
)
def import_cmd(
    source, path, commit, active, since, limit, project, use_llm,
    min_project, projects_only, cluster, consolidate, keep_noise, granular,
    group_by, match_known, known_only, llm_judge,
):
    """Import historical memory from another agent's export.

    Sources: chatgpt / claude (their data exports), claude-code (transcripts
    already on disk, auto-discovered when no path is given), generic / json
    (a folder of notes).

    Nothing lands blind: the default is a dry-run that only reports what it
    would import. ``--commit`` stages the memories (invisible until
    ``memee stage commit``); add ``--active`` to write them live. A whole
    import is reversible with ``memee forget --source import:<source>``.
    """
    from memee.engine.import_history import run_import

    since_dt = _parse_since(since) if since else None

    if source != "claude-code" and not path:
        raise click.ClickException(
            f"`memee import {source}` needs a path to the export "
            "(a file or folder)."
        )

    # Progress on a large export: a dot per conversation batch to stderr.
    total_seen = {"n": 0}

    def _progress(done, total):
        total_seen["n"] = total
        if total and total >= 50 and (done % 25 == 0 or done == total):
            click.echo(f"  … {done}/{total} conversations", err=True)

    try:
        summary = run_import(
            source, path,
            commit=commit, active=active,
            since=since_dt, limit=limit,
            project=project, use_llm=use_llm,
            min_project=min_project, projects_only=projects_only,
            cluster=cluster, consolidate=consolidate,
            keep_noise=keep_noise, granular=granular,
            group_by=group_by,
            match_known=match_known, known_only=known_only,
            llm_judge=llm_judge,
            progress=_progress,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc))

    if projects_only:
        if summary.match_known:
            click.echo(
                f"  known-project whitelist: on "
                f"({summary.known_projects} known projects in the brain)"
            )
        click.echo(summary.projects_line())
        for name, count in sorted(
            summary.projects.items(), key=lambda kv: (-kv[1], kv[0])
        ):
            suffix = f" ({count} conversations)" if count else ""
            click.echo(f"  • {name}{suffix}")
        if not commit:
            click.echo("  (dry-run — add --commit to create these projects)")
        return

    if summary.conversations == 0:
        click.echo(f"No conversations found for source '{source}'.")
        return

    click.echo(summary.summary_line())
    if summary.match_known:
        click.echo(
            f"  known-project whitelist: on "
            f"({summary.known_projects} known projects in the brain)"
        )
    if summary.consolidated and summary.group_mode:
        how = (
            "per detected project"
            if summary.group_mode == "project"
            else "per embedding cluster"
        )
        picked = " (auto)" if group_by == "auto" else ""
        click.echo(f"  grouping: {how}{picked}")
    if summary.clustered:
        click.echo(f"  {summary.clusters_line()}")
    if summary.reduction_ran:
        rs = summary.reduction_stats
        click.echo(
            "  reduction pass: "
            f"{rs.get('connections_created', 0)} connections, "
            f"{rs.get('semantic_duplicates_merged', 0)} duplicates merged, "
            f"{rs.get('promotions_applied', 0)} promoted."
        )
    for note in summary.notes:
        click.echo(f"  note: {note}", err=True)
    if commit and not active:
        click.echo(
            "  Review with `memee stage list`, then `memee stage commit --all`."
        )
    if commit:
        click.echo(
            f"  Roll back with `memee forget --source import:{source} --purge`."
        )


# ── Hard delete (v2.4.20 — plan 2.4) ────────────────────────────────────


@cli.command("forget")
@click.argument("hash_or_id", required=False)
@click.option(
    "--source", default="",
    help="Wholesale rollback: deprecate (or --purge) EVERY memory whose "
         "source_agent starts with this prefix, e.g. `--source import:chatgpt` "
         "to undo a whole import. Mutually exclusive with a hash argument.",
)
@click.option(
    "--purge", is_flag=True,
    help="Actually delete the row and everything that quotes it. "
         "Without this, the memory is deprecated: it stops appearing in "
         "briefings but its body and evidence trail survive.",
)
@click.option(
    "--reason", default="",
    help="Why. Stored on the memory when deprecating.",
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt")
def forget_cmd(hash_or_id, source, purge, reason, yes):
    """Deprecate a memory — or with ``--purge``, erase it for good.

    Deprecation is the normal ending: the router stops showing the
    memory, the row stays, and every validation that ever touched it
    remains auditable. That is what you want for knowledge that went
    stale.

    ``--purge`` is the other thing, for the case where the body itself
    must stop existing — a leaked secret, an erasure request. It deletes
    the memory, its tags, project links, validations, connections,
    impact rows and FTS entry, and leaves behind one audit event with
    the sha256 of what was there. It cannot be undone.

    ``--source <prefix>`` rolls back a whole batch at once — every memory
    whose ``source_agent`` starts with the prefix. This is how an import
    is undone: ``memee forget --source import:chatgpt --purge``.

    Accepts an 8-char hash, an id prefix, or the full id.
    """
    from memee.engine.citations import resolve, short_hash
    from memee.engine.lifecycle import deprecate_memory, purge_memory
    from memee.storage.audit import ACTION_DELETE, content_hash, log_event

    session = _db_session()

    # ── Bulk rollback by source prefix (import rollback) ──
    if source:
        if hash_or_id:
            click.echo(
                "memee forget: pass either a hash OR --source, not both.",
                err=True,
            )
            sys.exit(1)
            return
        _forget_by_source(session, source, purge, reason, yes)
        return

    if not hash_or_id:
        click.echo(
            "memee forget: give a memory hash/id, or --source <prefix> "
            "to roll back a batch.",
            err=True,
        )
        sys.exit(1)
        return

    memory = resolve(session, hash_or_id)
    if memory is None:
        click.echo(
            f"memee forget: no unique memory matches '{hash_or_id}' "
            "(unknown or ambiguous prefix). Try `memee search` for the id.",
            err=True,
        )
        sys.exit(1)
        return

    if not purge:
        if memory.maturity == "deprecated":
            click.echo(f"Already deprecated: {memory.title}")
            return
        deprecate_memory(
            session, memory, reason or "Deprecated via `memee forget`"
        )
        click.echo(f"Deprecated [mem:{short_hash(memory.id)}] {memory.title}")
        click.echo("  Body and evidence kept. Use --purge to delete for good.")
        return

    if not yes:
        click.echo(f"About to permanently delete [mem:{short_hash(memory.id)}]:")
        click.echo(f"  {memory.title}")
        click.echo(
            f"  {memory.type} · {memory.maturity} · "
            f"{memory.validation_count} validations"
        )
        click.echo("  This cannot be undone. Only a hash of the body survives.")
        if not click.confirm("Delete it?", default=False):
            click.echo("Aborted — nothing was deleted.")
            return

    memory_id = memory.id
    title = memory.title
    body_hash = content_hash(memory.content)

    # Tombstone first: ``before_hash`` can only be computed while the
    # body still exists, and the audit row must survive the delete —
    # which is exactly why ``audit_events.memory_id`` carries no FK.
    log_event(
        session,
        ACTION_DELETE,
        memory_id=memory_id,
        before_hash=body_hash,
        actor_agent=memory.source_agent or "",
        commit=True,
    )

    removed = purge_memory(session, memory)

    click.echo(f"Purged [mem:{short_hash(memory_id)}] {title}")
    detail = ", ".join(f"{v} {k}" for k, v in removed.items() if v)
    if detail:
        click.echo(f"  Also removed: {detail}")
    click.echo(f"  Tombstone: memee audit --memory {short_hash(memory_id)}")


@cli.command("restore")
@click.argument("hash_or_id", required=False)
@click.option("--aged-out", is_flag=True,
              help="Every memory retired by age alone (not by a judgement).")
@click.option("--type", "memory_type", default="",
              help="With --aged-out: only this type, e.g. decision.")
@click.option("--since", default="",
              help="With --aged-out: retired within this window, e.g. 30d.")
@click.option("--apply", "apply_", is_flag=True,
              help="With --aged-out: do it. Default is a dry run.")
def restore_cmd(hash_or_id, aged_out, memory_type, since, apply_):
    """Put a deprecated memory back into circulation."""
    from datetime import timedelta

    from memee.engine.citations import resolve, short_hash
    from memee.engine.lifecycle import aged_out_memories, restore_memory
    from memee.storage.models import utcnow

    if bool(hash_or_id) == bool(aged_out):
        raise click.UsageError("give a memory hash/id, or --aged-out.")
    session = _db_session()
    if hash_or_id:
        memory = resolve(session, hash_or_id)
        if memory is None:
            raise click.ClickException(f"no unique memory matches '{hash_or_id}'")
        if memory.maturity != "deprecated":
            click.echo(f"Not deprecated: {memory.title}")
            return
        restore_memory(session, memory)
        click.echo(f"Restored [mem:{short_hash(memory.id)}] {memory.title}")
        return
    cutoff = None
    if since:
        raw = since.strip().lower()
        if not raw.endswith("d") or not raw[:-1].isdigit():
            raise click.BadParameter("use days, e.g. 30d", param_hint="--since")
        cutoff = utcnow() - timedelta(days=int(raw[:-1]))
    rows = aged_out_memories(session, memory_type=memory_type, since=cutoff)
    for memory in rows:
        if apply_:
            restore_memory(session, memory, commit=False)
        else:
            click.echo(f"  [mem:{short_hash(memory.id)}] {memory.type}: {memory.title}")
    session.commit()
    click.echo(f"{'Restored' if apply_ else 'Would restore'} {len(rows)} memories.")
    if rows and not apply_:
        click.echo("Run with --apply to restore them.")


def _forget_by_source(session, prefix, purge, reason, yes):
    """Bulk deprecate / purge every memory with ``source_agent`` LIKE prefix%."""
    from memee.engine.import_history import forget_by_source
    from memee.storage.models import Memory

    matched = (
        session.query(Memory)
        .filter(Memory.source_agent.like(f"{prefix}%"))
        .count()
    )
    if matched == 0:
        click.echo(f"No memories match source prefix '{prefix}'.")
        return

    verb = "purge" if purge else "deprecate"
    if not yes:
        click.echo(
            f"About to {verb} {matched} memor{'y' if matched == 1 else 'ies'} "
            f"with source starting '{prefix}'."
        )
        if purge:
            click.echo("  --purge is irreversible; only a hash of each body survives.")
        if not click.confirm(f"{verb.capitalize()} them?", default=False):
            click.echo("Aborted — nothing was changed.")
            return

    result = forget_by_source(session, prefix, purge=purge, reason=reason)
    if purge:
        click.echo(f"Purged {result['purged']} memories (source '{prefix}').")
    else:
        click.echo(
            f"Deprecated {result['deprecated']} memories (source '{prefix}'). "
            "Bodies and evidence kept; use --purge to delete for good."
        )


# ── v2.4.21 (plan 4.1): body history ────────────────────────────────────


def _resolve_or_exit(session, hash_or_id: str, command: str):
    """Shared hash resolver for the history/diff/stage commands.

    Deliberately *not* staging-filtered: everything under this heading is
    an administration surface, and a staged memory you cannot address by
    hash is a staged memory you cannot review.
    """
    from memee.engine.citations import resolve

    memory = resolve(session, hash_or_id, include_staged=True)
    if memory is None:
        click.echo(
            f"memee {command}: no unique memory matches '{hash_or_id}' "
            "(unknown or ambiguous prefix). Try `memee search` for the id.",
            err=True,
        )
        sys.exit(1)
    return memory


@cli.command("history")
@click.argument("hash_or_id")
@click.option("--limit", "-n", default=20, help="Max revisions to show")
def history_cmd(hash_or_id, limit):
    """Show how a memory's body changed over time.

    ``rev 0`` is the memory as first recorded; every later revision holds
    the text that the change on that line replaced. The ``±`` column is
    the line diff-stat between that revision and whatever came next (the
    following revision, or the live row for the newest one), so reading
    down the list tells you the size of each edit without opening it.

    Retention keeps the newest ``MEMEE_MAX_REVISIONS`` (default 20) per
    memory, so ``rev`` numbers stay ordered but not necessarily dense.

    Accepts an 8-char hash, an id prefix, or the full id.
    """
    from memee.engine.citations import short_hash
    from memee.storage.revisions import diff_stat, history

    session = _db_session()
    memory = _resolve_or_exit(session, hash_or_id, "history")

    revisions = history(session, memory.id)
    if not revisions:
        click.echo(
            f"No revisions recorded for [mem:{short_hash(memory.id)}] "
            f"{memory.title}."
        )
        click.echo(
            "  Body history starts at the first write after v2.4.21; "
            "memories recorded before that have none until their next edit."
        )
        return

    click.echo(f"[mem:{short_hash(memory.id)}] {memory.title}")
    staged_note = " (staged)" if memory.status == "staged" else ""
    click.echo(f"  {len(revisions)} revision(s){staged_note}\n")

    shown = revisions[-limit:] if limit and limit > 0 else revisions
    for i, rev in enumerate(shown):
        # "What came next" is the following revision if there is one,
        # otherwise the live row.
        idx = revisions.index(rev)
        following = (
            revisions[idx + 1].content
            if idx + 1 < len(revisions)
            else memory.content
        )
        added, removed = diff_stat(rev.content, following)
        when = rev.changed_at.strftime("%Y-%m-%d %H:%M") if rev.changed_at else "?"
        click.echo(
            f"  rev {rev.rev:<4} {when}  {rev.change_kind:<12} "
            f"{(rev.changed_by or 'unknown')[:24]:<24} +{added}/-{removed}"
        )
        click.echo(f"       {(rev.title or '')[:80]}")
        if i == len(shown) - 1:
            click.echo(f"\n  Diff against current: memee diff {short_hash(memory.id)}")


@cli.command("diff")
@click.argument("hash_or_id")
@click.argument("rev", required=False, type=int, default=None)
def diff_cmd(hash_or_id, rev):
    """Unified diff between a stored revision and the memory as it is now.

    With no ``REV`` the newest revision is used, which answers the
    question people actually ask: *what did the last edit change?*
    Pass ``0`` to diff against the memory as originally recorded.
    """
    from memee.engine.citations import short_hash
    from memee.storage.revisions import get_revision, unified_diff

    session = _db_session()
    memory = _resolve_or_exit(session, hash_or_id, "diff")

    revision = get_revision(session, memory.id, rev)
    if revision is None:
        if rev is None:
            click.echo(
                f"memee diff: no revisions recorded for "
                f"[mem:{short_hash(memory.id)}] yet.",
                err=True,
            )
        else:
            click.echo(
                f"memee diff: revision {rev} not found for "
                f"[mem:{short_hash(memory.id)}] — see `memee history "
                f"{short_hash(memory.id)}`.",
                err=True,
            )
        sys.exit(1)
        return

    click.echo(f"[mem:{short_hash(memory.id)}] {memory.title}")
    when = (
        revision.changed_at.strftime("%Y-%m-%d %H:%M")
        if revision.changed_at
        else "?"
    )
    click.echo(
        f"  rev {revision.rev} ({revision.change_kind}, "
        f"{revision.changed_by or 'unknown'}, {when}) → current\n"
    )

    if (revision.title or "") != (memory.title or ""):
        click.echo(f"- title: {revision.title}")
        click.echo(f"+ title: {memory.title}\n")

    body = unified_diff(
        revision.content,
        memory.content,
        from_label=f"rev{revision.rev}",
        to_label="current",
    )
    if body:
        click.echo(body.rstrip("\n"))
    else:
        click.echo("  (body identical)")


# ── v2.4.21 (plan 4.4): staging ─────────────────────────────────────────


@cli.group()
def stage():
    """The staging pen: memories recorded but not yet in circulation.

    A staged memory has been through the quality gate exactly like any
    other — validated, deduplicated, scored — and then withheld. It does
    not reach briefings, search results, propagation, dream promotion,
    packs or CMAM until somebody commits it.

    This is for the write path's honest middle ground: an agent that
    learned something *probably* true should be able to say so without
    teaching it to the whole organisation on the spot.
    """


@stage.command("list")
@click.option("--limit", "-n", default=50, help="Max staged memories to show")
def stage_list_cmd(limit):
    """List everything currently waiting in the pen."""
    from memee.engine.citations import short_hash
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.staging import staged_memories

    session = _db_session()
    rows = (
        active_brain(staged_memories(session.query(Memory)))
        .order_by(Memory.created_at.desc())
        .limit(limit)
        .all()
    )
    if not rows:
        click.echo("Staging pen is empty.")
        return

    click.echo(f"{len(rows)} staged memor{'y' if len(rows) == 1 else 'ies'}:\n")
    for m in rows:
        when = m.created_at.strftime("%Y-%m-%d %H:%M") if m.created_at else "?"
        click.echo(f"  [mem:{short_hash(m.id)}] {m.title}")
        click.echo(
            f"      {m.type} · {when} · {m.source_agent or 'unknown'}"
        )
    click.echo("\n  memee stage commit <hash>   — put it into circulation")
    click.echo("  memee stage drop <hash>     — delete it, history included")


@stage.command("commit")
@click.argument("hash_or_id", required=False, default="")
@click.option("--all", "commit_all", is_flag=True, help="Commit the whole pen")
def stage_commit_cmd(hash_or_id, commit_all):
    """Move a staged memory (or the whole pen) into the live knowledge base.

    Writes an audit event (``promote_staged``) and a body revision
    (``change_kind=stage_commit``) per memory, so "when did this become
    visible, and who said so" stays answerable afterwards.
    """
    from memee.engine.citations import short_hash
    from memee.storage.audit import ACTION_PROMOTE_STAGED, log_event
    from memee.storage.models import Memory
    from memee.storage.revisions import (
        CHANGE_STAGE_COMMIT,
        record_revision,
        revision_context,
    )
    from memee.storage.staging import STATUS_ACTIVE, staged_memories

    if not hash_or_id and not commit_all:
        click.echo(
            "memee stage commit: give a hash or pass --all.", err=True
        )
        sys.exit(1)
        return

    session = _db_session()
    if commit_all:
        # Scope to the ACTIVE brain — `stage commit --all` must never promote
        # another brain's staged drafts into circulation.
        from memee.storage.brains import active_brain

        targets = active_brain(staged_memories(session.query(Memory))).all()
    else:
        memory = _resolve_or_exit(session, hash_or_id, "stage commit")
        if memory.status != "staged":
            click.echo(
                f"[mem:{short_hash(memory.id)}] is already active — "
                "nothing to commit."
            )
            return
        targets = [memory]

    if not targets:
        click.echo("Staging pen is empty — nothing to commit.")
        return

    # Committing changes visibility, not text, so the flush listener has
    # nothing to snapshot — the revision is written explicitly. The
    # context keeps the label right for any body change that *does* ride
    # along (there is none today; there will be when commit grows an
    # --edit flag).
    with revision_context(CHANGE_STAGE_COMMIT):
        for memory in targets:
            memory.status = STATUS_ACTIVE
            record_revision(session, memory, CHANGE_STAGE_COMMIT)
            log_event(session, ACTION_PROMOTE_STAGED, memory)
        session.commit()

    for memory in targets:
        click.echo(f"Committed [mem:{short_hash(memory.id)}] {memory.title}")
    click.echo(
        f"  {len(targets)} memor{'y' if len(targets) == 1 else 'ies'} now "
        "visible to briefings, search and propagation."
    )


@stage.command("drop")
@click.argument("hash_or_id")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt")
def stage_drop_cmd(hash_or_id, yes):
    """Delete a staged memory outright — body, history and all.

    Dropping is a hard delete, not a deprecation: a draft that was never
    in circulation has nothing to deprecate *from*. Its revisions go with
    it (``ON DELETE CASCADE``) and an audit tombstone with the sha256 of
    the body stays behind, exactly as for ``memee forget --purge``.
    """
    from memee.engine.citations import short_hash
    from memee.engine.lifecycle import purge_memory
    from memee.storage.audit import ACTION_DELETE, content_hash, log_event

    session = _db_session()
    memory = _resolve_or_exit(session, hash_or_id, "stage drop")

    if memory.status != "staged":
        click.echo(
            f"memee stage drop: [mem:{short_hash(memory.id)}] is active, not "
            "staged. Use `memee forget` for memories already in circulation.",
            err=True,
        )
        sys.exit(1)
        return

    if not yes:
        click.echo(f"About to delete staged [mem:{short_hash(memory.id)}]:")
        click.echo(f"  {memory.title}")
        click.echo("  This cannot be undone. Only a hash of the body survives.")
        if not click.confirm("Delete it?", default=False):
            click.echo("Aborted — nothing was deleted.")
            return

    memory_id = memory.id
    title = memory.title
    log_event(
        session,
        ACTION_DELETE,
        memory_id=memory_id,
        before_hash=content_hash(memory.content),
        actor_agent=memory.source_agent or "",
        commit=True,
    )
    removed = purge_memory(session, memory)

    click.echo(f"Dropped staged [mem:{short_hash(memory_id)}] {title}")
    detail = ", ".join(f"{v} {k}" for k, v in removed.items() if v)
    if detail:
        click.echo(f"  Also removed: {detail}")


def _review_choice() -> str:
    """One keystroke on a terminal, one line otherwise (pipes, tests)."""
    import sys as _sys

    prompt = "  [k]eep  [d]rop  [e]dit  [s]kip  [q]uit > "
    if _sys.stdin is not None and _sys.stdin.isatty():
        click.echo(prompt, nl=False)
        ch = click.getchar()
        click.echo(ch if ch.isprintable() else "")
        return ch.strip().lower()[:1]
    return (click.prompt(
        prompt.strip(), default="s", show_default=False, prompt_suffix=" ",
    ) or "s").strip().lower()[:1]


@stage.command("review")
@click.option("--batch", "-n", default=10, show_default=True,
              help="Rows to review in this sitting.")
@click.option("--no-personal", is_flag=True,
              help="Leave personal-realm rows (profile proposals) in the pen.")
def stage_review_cmd(batch, no_personal):
    """Review the pen one row at a time: k keep, d drop, e edit, s skip, q quit.

    The fast way to empty the staging pen. Shows title, body, quality and
    source for each staged memory and applies your decision with the same
    audit trail as `stage commit` / `stage drop`. Skipped rows stay in the
    pen; `q` stops without touching the rest.
    """
    import sys as _sys

    from memee.engine import stage_review

    session = _db_session()
    include_personal = not no_personal
    listing = stage_review.list_pen(
        session, limit=batch, include_personal=include_personal,
    )
    items = listing["items"]
    if not items:
        click.echo("Staging pen is empty — nothing to review.")
        return
    total = len(items)
    click.echo(f"{listing['total']} waiting; reviewing {total}.")
    tally = {"kept": 0, "dropped": 0, "skipped": 0, "edited": 0}
    tty = _sys.stdin is not None and _sys.stdin.isatty()

    for index, item in enumerate(items, 1):
        click.echo(stage_review.format_card(item, index=index, total=total))
        while True:
            choice = _review_choice()
            if choice == "k":
                res = stage_review.decide(
                    session, item["id"], "keep", include_personal=include_personal,
                    agent="stage-review-cli",
                )
            elif choice == "d":
                res = stage_review.decide(
                    session, item["id"], "drop", include_personal=include_personal,
                    agent="stage-review-cli",
                )
            elif choice == "e":
                title = click.prompt("  title", default=item["title"])
                if tty:
                    body = click.edit(item["content"]) or item["content"]
                else:
                    body = click.prompt("  content", default=item["content"])
                res = stage_review.decide(
                    session, item["id"], "edit", title=title,
                    content=body.strip(), include_personal=include_personal,
                    agent="stage-review-cli",
                )
            elif choice == "s":
                tally["skipped"] += 1
                res = None
            elif choice == "q":
                click.echo(
                    f"Stopped. kept {tally['kept']}, dropped {tally['dropped']}, "
                    f"skipped {tally['skipped']}."
                )
                return
            else:
                click.echo("  k, d, e, s or q.")
                continue
            if res is not None:
                if res["status"] == "kept":
                    tally["kept"] += 1
                    tally["edited"] += 1 if res.get("edited") else 0
                    click.echo("  kept")
                elif res["status"] == "dropped":
                    tally["dropped"] += 1
                    click.echo("  dropped")
                else:
                    click.echo(f"  {res['status']}: {res.get('reason', '')}")
                    continue  # rejected edit etc.: ask again
            break

    left = stage_review.pending_count(session, include_personal=include_personal)
    click.echo(
        f"\nDone: kept {tally['kept']} ({tally['edited']} edited), "
        f"dropped {tally['dropped']}, skipped {tally['skipped']}. "
        f"{left} still in the pen."
    )


@stage.command("auto")
@click.option(
    "--apply", "apply_", is_flag=True,
    help="Actually promote/merge/drop. Without it: dry run, nothing changes.",
)
@click.option(
    "--drop-stale", is_flag=True,
    help="Also hard-delete junk and rows older than MEMEE_STAGE_AUTO_STALE_DAYS "
         "(60) that never qualified. Off by default.",
)
@click.option(
    "--days", "min_days", type=float, default=None,
    help="Minimum days in the pen (default MEMEE_STAGE_AUTO_DAYS, 7).",
)
@click.option(
    "--min-quality", type=float, default=None,
    help="Minimum quality score (default MEMEE_STAGE_AUTO_MIN_QUALITY, 4.0).",
)
@click.option("--verbose", "-v", is_flag=True, help="One line per staged row.")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable report.")
def stage_auto_cmd(apply_, drop_stale, min_days, min_quality, verbose, as_json):
    """Promote the staged rows that have earned it (the pen's reviewer).

    A staged row enters circulation as a hypothesis when it has waited long
    enough, scores high enough, has no contradiction flag, is not personal or
    sensitive, is not junk (a verbatim chat message), and does not restate a
    memory already in circulation (those are merged into it instead). Audit:
    ``promote_staged`` by actor ``auto-promote``. Dry run by default; the
    nightly dream runs it applied unless MEMEE_STAGE_AUTO=0.
    """
    import json as _json

    from memee.engine.stage_auto import auto_stage, format_auto_report

    session = _db_session()
    report = auto_stage(
        session, apply=apply_, drop_stale=drop_stale,
        min_days=min_days, min_quality=min_quality,
    )
    if as_json:
        click.echo(_json.dumps(report, default=str, sort_keys=True))
        return
    click.echo(format_auto_report(report, verbose=verbose or report["dry_run"]))
    if report["dry_run"] and (report["promoted"] or report["merged"] or report["dropped"]):
        click.echo("Re-run with --apply to make this permanent.")


@stage.command("purge-junk")
@click.option(
    "--apply", "apply_", is_flag=True,
    help="Actually retire the matches. Without it: dry run, nothing changes.",
)
@click.option(
    "--purge", is_flag=True,
    help="Hard-delete (audit tombstone) instead of deprecating. Irreversible.",
)
def stage_purge_junk_cmd(apply_, purge):
    """Retire raw chat messages the regex correction miner minted as lessons.

    Examines only memories carrying that miner's signature ("Correction
    raised during the session:") and retires those whose quoted user turn is
    short and states no reason. Default is `forget`-style deprecation (row
    kept, briefing stops showing it, audit-logged with a reason).
    """
    from memee.engine.stage_auto import purge_junk

    session = _db_session()
    report = purge_junk(session, apply=apply_, purge=purge)
    mode = "DRY RUN" if report["dry_run"] else ("PURGED" if purge else "DEPRECATED")
    click.echo(
        f"[{mode}] examined {report['scanned']} miner-minted memor"
        f"{'y' if report['scanned'] == 1 else 'ies'}: "
        f"{report['matched']} junk, {report['kept']} kept."
    )
    for d in report["details"]:
        click.echo(f"  [mem:{d['hash']}] {d['type']}/{d['maturity']} ({d['reason']}) {d['title'][:70]}")
    if report["dry_run"] and report["matched"]:
        click.echo("Re-run with --apply to retire them.")


# ── v2.3.0: menubar miniapp ─────────────────────────────────────────────


@cli.group()
def bar():
    """Run the menubar miniapp (macOS-first, opt-in via ``[bar]`` extras).

    The miniapp is a *watching* surface: a small menubar item showing
    recent activity (last brief, recall counts, canon size) and a few
    click-actions (open state file, run dream, quit). All writes still
    go through the CLI / MCP / hooks — the menubar never edits state.

    Install GUI deps with ``pipx install --force 'memee[bar]'`` first.
    """


@bar.command("start")
def bar_start():
    """Run the menubar miniapp in the foreground.

    Quit via the menu item or Ctrl-C. For permanent install at login,
    use ``memee bar install`` which writes a macOS LaunchAgent.
    """
    from memee.bar.app import run

    sys.exit(run())


@bar.command("install")
def bar_install():
    """Install a macOS LaunchAgent so the miniapp autostarts on login.

    Writes ``~/Library/LaunchAgents/cz.memee.bar.plist`` and loads it
    with ``launchctl bootstrap`` (fall-back to ``launchctl load`` on
    older systems). Idempotent — re-running overwrites the plist and
    reloads it.
    """
    from memee.bar.launcher import install_launch_agent

    result = install_launch_agent()
    if result.ok:
        click.echo(
            f"  \033[32m✓\033[0m {result.message}\n"
            f"    \033[2m{result.plist_path}\033[0m"
        )
    else:
        click.echo(f"  \033[31m✗\033[0m {result.message}", err=True)
        sys.exit(1)


@bar.command("uninstall")
def bar_uninstall():
    """Remove the LaunchAgent and unload the bar miniapp."""
    from memee.bar.launcher import uninstall_launch_agent

    result = uninstall_launch_agent()
    if result.ok:
        click.echo(f"  \033[32m✓\033[0m {result.message}")
    else:
        click.echo(f"  \033[33m!\033[0m {result.message}", err=True)


@bar.command("doctor")
def bar_doctor():
    """Diagnose the menubar miniapp.

    Checks: platform support, ``rumps`` import, ``watchdog`` import,
    state file presence / freshness, LaunchAgent install status. Prints
    one line per check with green/yellow/red glyph.
    """
    from memee.bar.doctor import diagnose

    report = diagnose()
    for line in report["lines"]:
        click.echo(line)
    sys.exit(0 if report["ok"] else 1)


@bar.command("status")
def bar_status():
    """Print the menubar's status as text (no GUI needed)."""
    from memee.bar.app import bar_status_lines
    for line in bar_status_lines():
        click.echo(line)


@cli.group("dream-schedule")
def dream_schedule():
    """Schedule the nightly ``memee dream`` pass (launchd on macOS, cron on Linux).

    Dream propagates patterns across projects, connects related memories,
    resolves contradictions and promotes what has earned it. Nothing runs
    it on its own until this is installed.
    """


@dream_schedule.command("install")
@click.option("--hour", default=3, show_default=True, type=int)
@click.option("--minute", default=30, show_default=True, type=int)
def dream_schedule_install(hour, minute):
    """Install (or refresh) the nightly job. Idempotent."""
    from memee.scheduling import install_dream_schedule

    result = install_dream_schedule(hour=hour, minute=minute)
    if result.get("ok"):
        where = result.get("path") or result.get("line") or ""
        click.echo(f"  \033[32m✓\033[0m {result['message']}\n    \033[2m{where}\033[0m")
    else:
        click.echo(f"  \033[31m✗\033[0m {result['message']}", err=True)
        sys.exit(1)


@dream_schedule.command("remove")
def dream_schedule_remove():
    """Remove the nightly job. Idempotent."""
    from memee.scheduling import uninstall_dream_schedule

    result = uninstall_dream_schedule()
    glyph = "\033[32m✓\033[0m" if result.get("ok") else "\033[33m!\033[0m"
    click.echo(f"  {glyph} {result['message']}")
    sys.exit(0 if result.get("ok") else 1)


@dream_schedule.command("status")
def dream_schedule_status_cmd():
    """Show whether the nightly dream is scheduled, and when."""
    from memee.scheduling import dream_schedule_status

    s = dream_schedule_status()
    if not s.get("supported"):
        click.echo(f"  \033[2m-\033[0m scheduling unsupported on {s.get('platform')} "
                   f"— run `memee dream` manually")
    elif s.get("installed"):
        loaded = "" if s.get("loaded", True) else "  \033[33m(not loaded until next login)\033[0m"
        click.echo(f"  \033[32m✓\033[0m scheduled daily at {s.get('schedule') or '?'}{loaded}")
        click.echo(f"    \033[2m{s.get('path') or s.get('line', '')}\033[0m")
        click.echo(f"    \033[2mlog: {s.get('log')}\033[0m")
    else:
        click.echo("  \033[33m!\033[0m not scheduled — run: memee dream-schedule install")


@cli.command("api")
@click.option("--host", default="127.0.0.1", show_default=True,
              help="Bind address. Non-loopback requires MEMEE_TOKEN.")
@click.option("--port", default=7878, show_default=True, type=int)
@click.option("--reload", is_flag=True, help="Auto-reload on source edits (development).")
@click.option("--log-level", default="info", show_default=True)
@click.option("--allow-insecure", is_flag=True,
              help="Bind off-loopback without MEMEE_TOKEN. The GET endpoints are "
                   "unauthenticated — only for an already-private interface.")
def api(host, port, reload, log_level, allow_insecure):
    """Serve the REST API: GET reads plus token-gated writes.

    \b
    memee api                                  # 127.0.0.1:7878
    MEMEE_TOKEN=… memee api --host 100.x.y.z   # writes unlocked, LAN bind allowed

    Writes (record, validate, invalidate, retire, context) require
    ``Authorization: Bearer $MEMEE_TOKEN``; with no token set they answer 403.
    Needs the ``api`` extra: pip install "memee[api]".
    See docs/remote-serve.md for REST vs MCP.
    """
    from memee.api.server import ApiConfigError, run

    # Long-lived process: embed memories at write time instead of deferring
    # to the nightly dream backfill. setdefault so an explicit
    # MEMEE_EMBED_AT_WRITE=0 still wins; the env var (not just the in-process
    # flag) also survives into a ``--reload`` worker subprocess.
    os.environ.setdefault("MEMEE_EMBED_AT_WRITE", "1")
    from memee.engine.embeddings import (
        enable_write_time_embedding, warm_model_async)
    enable_write_time_embedding()
    warm_model_async()

    try:
        run(host, port, reload=reload, log_level=log_level,
            allow_insecure=allow_insecure)
    except ApiConfigError as exc:
        click.echo(f"  \033[31m✗\033[0m {exc}", err=True)
        sys.exit(2)


# Commands that live in their own modules (one line each keeps merges quiet).
from memee.cli_capture import capture  # noqa: E402
from memee.cli_decompose import decompose  # noqa: E402
from memee.cli_project import project_merge  # noqa: E402
from memee.cli_sync import sync  # noqa: E402

cli.add_command(capture)
cli.add_command(decompose)
cli.add_command(sync)
project.add_command(project_merge)
cli.add_command(__import__("memee.cli_eval", fromlist=["eval_group"]).eval_group)
cli.add_command(__import__("memee.cli_scope", fromlist=["scope_group"]).scope_group)
cli.add_command(__import__("memee.cli_scope", fromlist=["sensitivity_cmd"]).sensitivity_cmd)
cli.add_command(__import__("memee.cli_team", fromlist=["team"]).team)
cli.add_command(__import__("memee.cli_gateway", fromlist=["gateway"]).gateway)
cli.add_command(__import__("memee.cli_supersede", fromlist=["supersede"]).supersede)
cli.add_command(__import__("memee.cli_supersede", fromlist=["gloss"]).gloss)
cli.add_command(__import__("memee.cli_supersede", fromlist=["currency"]).currency)
cli.add_command(__import__("memee.cli_supersede", fromlist=["proof"]).proof)
cli.add_command(__import__("memee.cli_consolidate", fromlist=["consolidate_group"]).consolidate_group)



def main() -> None:
    """Console-script entry point with clean top-level error handling.

    Wraps ``cli()`` so an uncaught engine exception surfaces as
    ``memee: <error>`` + exit 1 instead of a raw Python traceback.
    Set ``MEMEE_DEBUG=1`` to re-raise the original exception for debugging.

    Click's own errors (``ClickException``, ``Abort``, ``SystemExit``) are
    passed through unchanged so Click's usage/help/exit-code logic still
    works, and tests using ``CliRunner`` (which invokes ``cli`` directly)
    are unaffected.
    """
    import os
    import sys

    try:
        cli()  # Click handles its own exit via SystemExit
    except click.ClickException:
        raise
    except (SystemExit, KeyboardInterrupt):
        raise
    except Exception as e:
        click.echo(f"memee: {e}", err=True)
        if os.environ.get("MEMEE_DEBUG"):
            raise
        sys.exit(1)
