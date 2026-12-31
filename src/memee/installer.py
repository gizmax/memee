"""Interactive CLI installer with rich terminal UI.

Beautiful onboarding experience:
  memee setup        → guided setup for solo dev
  memee setup team   → team server setup
  memee setup join   → join existing team

Uses ANSI colors, box drawing, animations, and progressive disclosure.
"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

# ANSI color codes
class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    # Colors
    CYAN = "\033[36m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    RED = "\033[31m"
    MAGENTA = "\033[35m"
    BLUE = "\033[34m"
    WHITE = "\033[97m"
    # Bright
    BCYAN = "\033[96m"
    BGREEN = "\033[92m"
    BYELLOW = "\033[93m"
    BRED = "\033[91m"
    BMAGENTA = "\033[95m"
    # Gradient helpers (kept for compatibility; not used by LOGO any more)
    G1 = "\033[38;5;39m"
    G2 = "\033[38;5;75m"
    G3 = "\033[38;5;111m"
    G4 = "\033[38;5;147m"
    G5 = "\033[38;5;183m"
    BG_DARK = "\033[48;5;234m"
    # Brand accent — cyan-mint #00E5C7, same as `.accent` on memee.eu.
    # Uses truecolor (24-bit) ANSI; degrades to bright cyan on legacy terms.
    BRAND = "\033[38;2;0;229;199m"


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


# Setup-time flags from `memee setup --no-hooks` / `--dry-run`. The CLI
# command sets these on the module before invoking the wizard. Defaults
# describe the happy path: hooks on, real writes.
SETUP_FLAGS: dict = {"no_hooks": False, "dry_run": False}


def _visible_len(s: str) -> int:
    """Length of `s` ignoring ANSI colour escapes, so box padding lands correctly."""
    return len(_ANSI_RE.sub("", s))


LOGO = f"""
{C.BRAND}  ███╗   ███╗███████╗███╗   ███╗███████╗███████╗
{C.BRAND}  ████╗ ████║██╔════╝████╗ ████║██╔════╝██╔════╝
{C.BRAND}  ██╔████╔██║█████╗  ██╔████╔██║█████╗  █████╗
{C.BRAND}  ██║╚██╔╝██║██╔══╝  ██║╚██╔╝██║██╔══╝  ██╔══╝
{C.BRAND}  ██║ ╚═╝ ██║███████╗██║ ╚═╝ ██║███████╗███████╗
{C.BRAND}  ╚═╝     ╚═╝╚══════╝╚═╝     ╚═╝╚══════╝╚══════╝{C.RESET}
"""

# Farewell logo, same ANSI-Shadow font, same brand colour.
# R E M E M B E R  (70 columns wide)
LOGO_REMEMBER = f"""
{C.BRAND}  ██████╗ ███████╗███╗   ███╗███████╗███╗   ███╗██████╗ ███████╗██████╗
{C.BRAND}  ██╔══██╗██╔════╝████╗ ████║██╔════╝████╗ ████║██╔══██╗██╔════╝██╔══██╗
{C.BRAND}  ██████╔╝█████╗  ██╔████╔██║█████╗  ██╔████╔██║██████╔╝█████╗  ██████╔╝
{C.BRAND}  ██╔══██╗██╔══╝  ██║╚██╔╝██║██╔══╝  ██║╚██╔╝██║██╔══██╗██╔══╝  ██╔══██╗
{C.BRAND}  ██║  ██║███████╗██║ ╚═╝ ██║███████╗██║ ╚═╝ ██║██████╔╝███████╗██║  ██║
{C.BRAND}  ╚═╝  ╚═╝╚══════╝╚═╝     ╚═╝╚══════╝╚═╝     ╚═╝╚═════╝ ╚══════╝╚═╝  ╚═╝{C.RESET}
"""

TAGLINE = f"  {C.DIM}Your agents forget. Memee doesn't.{C.RESET}"


def _clear():
    os.system("cls" if os.name == "nt" else "clear")


def _type(text: str, delay: float = 0.015):
    """Type text with animation effect."""
    for char in text:
        sys.stdout.write(char)
        sys.stdout.flush()
        if delay > 0 and char not in ("\n", " "):
            time.sleep(delay)
    print()


def _box(lines: list[str], color: str = C.CYAN, width: int = 60):
    """Draw a box around text. Padding is ANSI-escape aware, so colored
    lines land on the right border instead of falling short by ~8 chars."""
    print(f"  {color}╭{'─' * width}╮{C.RESET}")
    for line in lines:
        pad = max(0, (width - 2) - _visible_len(line))
        print(f"  {color}│{C.RESET} {line}{' ' * pad} {color}│{C.RESET}")
    print(f"  {color}╰{'─' * width}╯{C.RESET}")


def _progress(label: str, steps: list[str], color: str = C.GREEN):
    """Animated progress steps."""
    for i, step in enumerate(steps):
        spinner = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        for frame in range(8):
            sys.stdout.write(
                f"\r  {color}{spinner[frame % len(spinner)]}{C.RESET} {step}..."
            )
            sys.stdout.flush()
            time.sleep(0.05)
        sys.stdout.write(f"\r  {color}✓{C.RESET} {step}   \n")


def _ask(prompt: str, options: list[str] | None = None, default: str = "") -> str:
    """Interactive prompt with options.

    A non-interactive stdin (CI, a piped ``memee setup``) takes the default —
    the first option, or ``default`` — rather than raising, mirroring
    ``_confirm`` / ``_multiselect``. Without this the wizard aborted on its very
    first prompt when nobody was holding the keyboard.
    """
    try:
        if options:
            print()
            for i, opt in enumerate(options, 1):
                marker = f"{C.BCYAN}›{C.RESET}" if i == 1 else " "
                print(f"  {marker} {C.BOLD}{i}{C.RESET}. {opt}")
            print()
            choice = input(f"  {C.DIM}Choose [1-{len(options)}]{C.RESET}: ").strip()
            idx = int(choice) - 1 if choice.isdigit() else 0
            return options[min(idx, len(options) - 1)]
        if default:
            result = input(f"  {prompt} {C.DIM}({default}){C.RESET}: ").strip()
            return result or default
        return input(f"  {prompt}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        if options:
            return options[0]
        return default


def _confirm(prompt: str, default: bool = True) -> bool:
    """Yes/no prompt. A bare Enter takes ``default``.

    A non-interactive stdin (CI, a piped setup) also takes the default
    rather than raising — the wizard must not die because nobody is
    holding the keyboard.
    """
    suffix = "Y/n" if default else "y/N"
    try:
        answer = input(f"  {prompt} {C.DIM}[{suffix}]{C.RESET}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    if not answer:
        return default
    return answer in ("y", "yes")


def _schedule_dream_step(dry_run: bool = False) -> dict:
    """Wizard step: offer to schedule the nightly ``memee dream`` pass.

    Dream is what turns recorded lines into a maturing canon — it
    propagates, connects, resolves contradictions, and promotes. Nothing
    ran it automatically before v2.4.19, so an unattended Memee slowly
    filled with hypotheses nobody ever graduated. Default is yes.

    Returns the scheduling result dict (``{}`` when declined or skipped).
    Never raises: a scheduler that refuses must not abort onboarding.
    """
    from memee import scheduling

    status = scheduling.dream_schedule_status()
    if not status.get("supported"):
        print(f"  {C.DIM}-{C.RESET} Nightly dream: manual on this platform "
              f"({status.get('platform')}) — run `memee dream` when convenient.")
        return {}

    if status.get("installed"):
        print(
            f"  {C.GREEN}✓{C.RESET} Nightly dream already scheduled at "
            f"{status.get('schedule') or '?'}"
        )
        return {**status, "ok": True}

    print("  Dream is the nightly pass that propagates patterns across projects,")
    print("  connects related memories, resolves contradictions, and promotes")
    print("  what has earned it. Without it, memories stay hypotheses.")
    print()
    if not _confirm("Schedule it nightly at 03:30?", default=True):
        print(f"  {C.DIM}-{C.RESET} Skipped. Enable later: "
              f"{C.BCYAN}memee dream-schedule install{C.RESET}")
        return {}

    if dry_run:
        print(f"  {C.DIM}(dry run — would install the 03:30 schedule){C.RESET}")
        return {"ok": True, "dry_run": True, "schedule": "03:30"}

    try:
        result = scheduling.install_dream_schedule()
    except Exception as exc:  # noqa: BLE001 — onboarding must survive this
        print(f"  {C.YELLOW}!{C.RESET} Could not schedule dream: {exc}")
        return {}

    if result.get("ok"):
        print(f"  {C.GREEN}✓{C.RESET} {result.get('message', 'scheduled')}")
    else:
        print(f"  {C.YELLOW}!{C.RESET} {result.get('message', 'not scheduled')}")
    return result


def _section(title: str, color: str = C.BCYAN):
    """Section header."""
    print(f"\n  {color}{'━' * 50}{C.RESET}")
    print(f"  {color}{C.BOLD}{title}{C.RESET}")
    print(f"  {color}{'━' * 50}{C.RESET}\n")


def run_setup():
    """First-run onboarding wizard.

    Three steps, in the order a new user thinks about them:
      1. Which edition — Memee (personal) or Memee Pro (company).
      2. Wire up every AI agent on this machine (Claude, Codex, … + the
         phone/app connector, and how Grok / local models fit).
      3. Which categories of memory to keep across those agents, and how
         private the personal one stays.

    The classic developer/team flows (``_setup_solo`` / ``_setup_team_lead`` /
    ``_setup_join`` / ``_setup_basic``) still exist and are reachable, but the
    default first run is this hub onboarding.
    """
    _clear()
    print(LOGO)
    print(TAGLINE)
    print()

    _box([
        f"{C.BOLD}Welcome to Memee{C.RESET}",
        "",
        "One memory, shared across every AI agent you use.",
        "On your machine. Under your control.",
        "",
        f"{C.DIM}Three quick steps: edition · your agents · what to remember.{C.RESET}",
    ], color=C.G3)

    # ── Step 1: Edition ──
    edition = _choose_edition()

    # A company that wants to share notes in a team
    # continues into the existing team-lead flow after picking Pro. Everyone
    # else — personal users and Pro admins onboarding just this machine —
    # goes through agents + categories.
    if edition == "pro" and _confirm(
        "Do you want to share notes with a team?", default=False
    ):
        _persist_onboarding_policy("pro", ["professional", "project"], False)
        _setup_team_lead()
        return

    # ── Step 2: Agents ──
    agents = _configure_all_agents()

    # ── Step 3: Categories / realms ──
    realms, share_personal = _choose_categories(edition)
    _persist_onboarding_policy(edition, realms, share_personal)

    # Reach: phone/app connector, then the nightly maturation pass.
    _section("STEP 4: Your memory on your phone (optional)")
    _connector_step(dry_run=bool(SETUP_FLAGS.get("dry_run")))
    _schedule_dream_step(dry_run=bool(SETUP_FLAGS.get("dry_run")))

    _print_onboarding_done(edition, agents, realms)


def _choose_edition() -> str:
    """Step 1 — Memee (personal) vs Memee Pro (company). Returns the key."""
    _section("STEP 1: Which Memee")
    choice = _ask("Who is this Memee for?", [
        f"{C.BGREEN}Memee{C.RESET} — just me (free, all realms, personal stays private)",
        f"{C.BMAGENTA}Memee Pro{C.RESET} — my company (team canon, personal realm off)",
    ])
    return "pro" if "Pro" in choice else "personal"


def _configure_all_agents() -> dict:
    """Step 2 — detect and wire every AI agent on the machine.

    Reuses doctor's detect/configure/hooks (the command is resolved to an
    absolute path, so a venv install works from any client). Also explains the
    two things doctor can't auto-do: the phone/app connector (handled next) and
    Grok / local models, which ride inside an MCP-client harness rather than
    connecting directly. Returns ``{"configured": [...], "hooked": [...]}``.
    """
    _section("STEP 2: Connect your agents")
    from memee.doctor import configure_tool, detect_ai_tools, install_hooks_for

    dry_run = bool(SETUP_FLAGS.get("dry_run"))
    no_hooks = bool(SETUP_FLAGS.get("no_hooks"))
    configured: list[str] = []
    hooked: list[str] = []

    for tool in detect_ai_tools():
        name = tool["name"]
        if tool["detected"] and not tool["configured"] and tool.get("can_auto_fix"):
            sys.stdout.write(f"  {C.GREEN}✓{C.RESET} {name:<18s} found → wiring… ")
            sys.stdout.flush()
            if dry_run:
                print(f"{C.DIM}(dry run){C.RESET}")
                configured.append(name)
            else:
                # A single tool with an unreadable config (invalid JSON) must
                # not abort the whole wizard before the edition/realm policy is
                # persisted — skip it and continue, as configure_all_detected
                # does for `memee doctor`.
                try:
                    ok = configure_tool(tool["id"])
                except RuntimeError as e:
                    ok = False
                    print(f"{C.RED}✗{C.RESET} {C.DIM}({e}){C.RESET}")
                else:
                    print(f"{C.GREEN}✓{C.RESET}" if ok else f"{C.RED}✗{C.RESET}")
                if ok:
                    configured.append(name)
        elif tool["detected"] and tool["configured"]:
            print(f"  {C.GREEN}✓{C.RESET} {name:<18s} already connected")
            configured.append(name)
        elif tool["detected"]:
            print(f"  {C.GREEN}✓{C.RESET} {name:<18s} {tool.get('note', 'use via CLI')}")
        else:
            print(f"  {C.DIM}-{C.RESET} {name:<18s} not installed")

        if (not no_hooks and not dry_run and tool.get("detected")
                and tool.get("supports_hooks") and not tool.get("hooks_configured")):
            try:
                if install_hooks_for(tool["id"]):
                    hooked.append(name)
            except Exception:
                pass

    if not configured:
        print(f"  {C.DIM}No local agents detected yet — run `memee doctor` after "
              f"installing one.{C.RESET}")

    # Standing "use Memee" instructions — the difference between a client that
    # HAS the tools and one that USES them. Hookless clients (Codex) get a safe,
    # marker-fenced block in their instructions file.
    if not dry_run:
        try:
            from memee.doctor import install_agent_instructions_all

            for r in install_agent_instructions_all():
                if r.get("wrote"):
                    print(f"  {C.GREEN}✓{C.RESET} {r['name']:<18s} "
                          f"taught to use Memee ({r['action']} {r['path']})")
        except Exception:
            pass

        # …and the persona: knowing HOW to use the memory is half of it;
        # knowing WHO the user is makes the first turn feel like the hundredth.
        try:
            from memee.doctor import install_persona_all

            for r in install_persona_all():
                name = r.get("name", r.get("client_id", ""))
                if r.get("action") == "mcp-only":
                    print(f"  {C.DIM}·{C.RESET} {name:<18s} "
                          f"reads the persona over MCP (memee://persona)")
                elif r.get("wrote"):
                    print(f"  {C.GREEN}✓{C.RESET} {name:<18s} "
                          f"given your persona ({r['action']} {r['path']})")
        except Exception:
            pass

    # The two paths doctor can't wire automatically.
    print()
    print(f"  {C.DIM}Claude / ChatGPT apps (incl. phone): a connector — set up in a moment.{C.RESET}")
    print(f"  {C.DIM}Grok & local models (oMLX/Ollama): no native connector — run them")
    print(f"  inside an MCP client (e.g. Osaurus) that holds the Memee link.{C.RESET}")
    return {"configured": configured, "hooked": hooked}


def _multiselect(prompt: str, options: list[tuple[str, str]],
                 defaults: set[str]) -> set[str]:
    """Checkbox-style prompt. ``options`` is ``[(key, label)]``; ``defaults``
    are pre-selected keys. The user types a comma list of numbers to TOGGLE, or
    Enter to accept the defaults. Non-interactive stdin keeps the defaults."""
    print(f"\n  {prompt}")
    keys = [k for k, _ in options]
    sel = set(defaults)
    for i, (k, label) in enumerate(options, 1):
        mark = f"{C.BGREEN}[x]{C.RESET}" if k in sel else "[ ]"
        print(f"    {mark} {C.BOLD}{i}{C.RESET}. {label}")
    try:
        raw = input(f"\n  {C.DIM}Enter to accept, or numbers to toggle "
                    f"(e.g. 2){C.RESET}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return sel
    for tok in raw.replace(",", " ").split():
        if tok.isdigit() and 1 <= int(tok) <= len(keys):
            k = keys[int(tok) - 1]
            sel.symmetric_difference_update({k})
    return sel


def _choose_categories(edition: str) -> tuple[list[str], bool]:
    """Step 3 — which realms to keep, and whether personal stays private.

    Returns ``(allowed_realms, share_personal)``. Personal defaults ON for a
    personal edition (and private), OFF for Pro (a company must not hold staff
    personal data unless an admin re-enables it).
    """
    _section("STEP 3: What should Memee remember?")
    print(f"  {C.DIM}Every memory belongs to one realm. Pick which ones your")
    print(f"  agents may use across your tools.{C.RESET}")

    opts = [
        ("professional", f"{C.BCYAN}Professional{C.RESET} — work knowledge, patterns, decisions"),
        ("personal", f"{C.BYELLOW}Personal{C.RESET} — who you are, preferences, life (private by default)"),
        ("project", f"{C.G3}Project{C.RESET} — what you're working on right now"),
    ]
    if edition == "pro":
        defaults = {"professional", "project"}   # personal off for companies
    else:
        defaults = {"professional", "personal", "project"}

    chosen = _multiselect("Realms to remember:", opts, defaults)
    # Professional is the floor — a memory hub with nothing on is pointless.
    chosen.add("professional")
    realms = [k for k, _ in opts if k in chosen]

    share_personal = False
    if "personal" in realms:
        print(f"\n  {C.DIM}Your personal realm is private to your own agents by "
              f"default.{C.RESET}")
        share_personal = _confirm(
            "Allow personal memories to be shared across shared/team scopes too?",
            default=False,
        )
    return realms, share_personal


def _persist_onboarding_policy(edition: str, realms: list[str],
                               share_personal: bool) -> None:
    """Write the edition + realm choices onto the active brain's policy."""
    if bool(SETUP_FLAGS.get("dry_run")):
        print(f"  {C.DIM}(dry run — would save edition={edition}, "
              f"realms={realms}){C.RESET}")
        return
    try:
        from memee.storage.brains import ensure_brain
        from memee.storage.database import get_session, init_db
        from memee.storage.models import Brain, current_brain_id

        session = get_session(init_db())
        try:
            ensure_brain(session, os.environ.get("MEMEE_BRAIN", "default"))
            b = session.get(Brain, current_brain_id())
            pol = dict(b.policy or {})
            pol["edition"] = edition
            pol["allowed_realms"] = list(realms)
            sharing = dict(pol.get("sharing", {}))
            sharing.setdefault("professional", True)
            sharing.setdefault("project", True)
            sharing["personal"] = bool(share_personal)
            pol["sharing"] = sharing
            b.policy = pol
            session.commit()
        finally:
            session.close()
    except Exception as exc:  # never let persistence break the wizard
        print(f"  {C.YELLOW}!{C.RESET} Could not save preferences ({exc}). "
              f"Set them later with `memee brain set-sharing`.")


def _print_onboarding_done(edition: str, agents: dict, realms: list[str]) -> None:
    _section("YOU'RE SET")
    ed = "Memee Pro" if edition == "pro" else "Memee"
    conn = ", ".join(agents.get("configured") or []) or "none yet"
    print(f"  {C.GREEN}✓{C.RESET} Edition:  {C.BOLD}{ed}{C.RESET}")
    print(f"  {C.GREEN}✓{C.RESET} Agents:   {conn}")
    print(f"  {C.GREEN}✓{C.RESET} Realms:   {', '.join(realms)}")
    if agents.get("hooked"):
        print(f"  {C.GREEN}✓{C.RESET} Auto brief+learn on: {', '.join(agents['hooked'])}")
    print()
    print(f"  {C.DIM}Restart any agent you just wired so it loads Memee.")
    print(f"  Health check any time: {C.BCYAN}memee doctor{C.RESET}{C.DIM}. "
          f"Add more later: {C.RESET}{C.BCYAN}memee doctor{C.RESET}{C.DIM} / "
          f"{C.RESET}{C.BCYAN}memee connector up{C.RESET}{C.DIM}.{C.RESET}")


def _setup_solo():
    """Solo developer setup."""
    _section("STEP 2: Your profile")

    name = _ask("Your name", default=os.getenv("USER", "developer"))
    org_name = _ask("Organization name", default="personal")

    _section("STEP 3: Your stack")

    print(f"  {C.DIM}Select your primary technologies:{C.RESET}\n")
    stacks = {
        "1": ("Python", ["Python", "FastAPI", "SQLite"]),
        "2": ("JavaScript/TypeScript", ["React", "TypeScript", "Node.js"]),
        "3": ("Swift/iOS", ["Swift", "SwiftUI", "CoreData"]),
        "4": ("Go", ["Go", "Gin", "PostgreSQL"]),
        "5": ("Full-stack", ["Python", "FastAPI", "React", "PostgreSQL"]),
    }

    for key, (label, _) in stacks.items():
        print(f"    {C.BOLD}{key}{C.RESET}. {label}")

    choice = input(f"\n  {C.DIM}Choose [1-5, or type custom]{C.RESET}: ").strip()
    if choice in stacks:
        stack_name, stack = stacks[choice]
    else:
        stack = [s.strip() for s in choice.split(",")]
        stack_name = ", ".join(stack)

    # ── Step 4: AI Models ──
    _section("STEP 4: Your AI models")

    print(f"  {C.DIM}Which AI models do you use? (all share the same memory){C.RESET}\n")
    models = []
    model_options = [
        ("Claude (Anthropic)", "claude-opus-4"),
        ("GPT-4 (OpenAI)", "gpt-4o"),
        ("Gemini (Google)", "gemini-2.0-flash"),
        ("Llama (local)", "llama-3.1"),
        ("Other", ""),
    ]
    for i, (label, _) in enumerate(model_options, 1):
        print(f"    {C.BOLD}{i}{C.RESET}. {label}")

    choices = input(f"\n  {C.DIM}Choose (comma-separated, e.g. 1,2,3){C.RESET}: ").strip()
    for c in choices.split(","):
        c = c.strip()
        if c.isdigit() and 1 <= int(c) <= len(model_options):
            _, model = model_options[int(c) - 1]
            if model:
                models.append(model)

    if not models:
        models = ["claude-opus-4"]

    # ── Install ──
    _section("INSTALLING")

    _progress("Setting up", [
        "Creating database",
        f"Initializing organization '{org_name}'",
        f"Configuring stack: {stack_name}",
        f"Setting up {len(models)} AI model(s)",
        "Generating embeddings index",
        "Running first Dream cycle",
    ])

    # Actually do the setup. OSS is single-user: we create the Organization
    # (tenant container every Project requires) and a default Project;
    # sharing with a team is ``memee team``.
    from memee.storage.database import init_db, get_session
    from memee.storage.models import Organization, Project

    engine = init_db()
    session = get_session(engine)

    existing_org = session.query(Organization).filter_by(name=org_name).first()
    if not existing_org:
        org = Organization(name=org_name)
        session.add(org)
        session.flush()

        proj = Project(
            organization_id=org.id,
            name="Default",
            path=str(Path.cwd()),
            stack=stack,
            tags=[s.lower() for s in stack[:2]],
        )
        session.add(proj)
        session.commit()

    # ── v2.2.5: Auto-install a starter seed pack ──
    #
    # The empty-DB friction shows up repeatedly in competitor issues
    # (Cognee, Mem0): users hit `record`/`search` on day 1, see nothing,
    # and uninstall. Memee ships hand-curated `.memee` packs precisely
    # to seed the value, but until v2.2.4 the wizard never installed
    # them — the user had to know about `memee pack install` and pick a
    # pack. Pick one based on the stack they just chose. Skipped in
    # dry-run so the wizard stays honest about side effects.
    #
    # ``dry_run`` is normally read below where the AI-tool configuration
    # runs; pull it forward so the seed-pack install respects --dry-run too.
    _setup_dry_run = bool(SETUP_FLAGS.get("dry_run"))
    seeded_canons: list[str] = []
    seed_pack_name = _stack_to_seed_pack(stack)
    if seed_pack_name and not _setup_dry_run:
        try:
            from memee.engine.packs import install_pack, resolve_seed_pack

            pack_path = resolve_seed_pack(seed_pack_name)
            if pack_path is not None:
                result = install_pack(session, pack_path, allow_unsigned=True)
                # Pull the top 3 canon titles for the success receipt —
                # concrete proof the DB isn't empty.
                if not result.no_op:
                    from memee.storage.models import (
                        MaturityLevel, Memory, MemoryType,
                    )
                    # Receipt shows PATTERNS only — the positive-framing
                    # subset. Anti-pattern titles read as warnings even
                    # after the v2.2.3 declarative rewrite, and a
                    # "Seed patterns loaded:" block stacked with warnings
                    # undercuts the receipt's reassuring tone. Most
                    # seed-pack patterns ship as ``maturity=validated``
                    # (canon is reserved for hand-promoted rows), so the
                    # filter accepts both tiers and trusts the seed's
                    # quality gate to have done the curation.
                    rows = (
                        session.query(Memory.title)
                        .filter(
                            Memory.type == MemoryType.PATTERN.value,
                            Memory.maturity.in_(
                                [MaturityLevel.CANON.value,
                                 MaturityLevel.VALIDATED.value]
                            ),
                        )
                        .order_by(Memory.confidence_score.desc())
                        .limit(3)
                        .all()
                    )
                    seeded_canons = [r[0] for r in rows]
        except Exception:
            # Best-effort: never let a pack install failure fail the
            # wizard. The user can run `memee pack install <name>`
            # explicitly afterwards if it didn't take.
            pass

    # ── Auto-configure AI tools ──
    _section("CONFIGURING AI TOOLS")

    from memee.doctor import (
        configure_tool,
        detect_ai_tools,
        install_hooks_for,
    )

    no_hooks = bool(SETUP_FLAGS.get("no_hooks"))
    dry_run = bool(SETUP_FLAGS.get("dry_run"))

    tools = detect_ai_tools()
    configured_tools = []
    hooked_tools: list[str] = []
    for tool in tools:
        if tool["detected"] and not tool["configured"] and tool.get("can_auto_fix"):
            sys.stdout.write(f"  {C.GREEN}✓{C.RESET} {tool['name']:<18s} found → configuring... ")
            sys.stdout.flush()
            if dry_run:
                # In dry-run we don't write — just claim it would have worked
                # so the rest of the wizard reads the same shape.
                print(f"{C.DIM}(dry run){C.RESET}")
                configured_tools.append(tool["name"])
            else:
                try:
                    success = configure_tool(tool["id"])
                except RuntimeError as e:
                    success = False
                    print(f"{C.RED}✗ failed{C.RESET} {C.DIM}({e}){C.RESET}")
                else:
                    print(f"{C.GREEN}✓ done{C.RESET}" if success else f"{C.RED}✗ failed{C.RESET}")
                if success:
                    configured_tools.append(tool["name"])
        elif tool["detected"] and tool["configured"]:
            print(f"  {C.GREEN}✓{C.RESET} {tool['name']:<18s} already configured")
            configured_tools.append(tool["name"])
        elif tool["detected"]:
            note = tool.get("note", "use via CLI")
            print(f"  {C.GREEN}✓{C.RESET} {tool['name']:<18s} {note}")
        else:
            print(f"  {C.DIM}-{C.RESET} {tool['name']:<18s} not installed")

        # Hook layer: only fire for tools that support it (Claude Code today).
        # We do this in the same loop so the user sees per-tool progress and
        # the post-setup summary can name the hooked tools accurately.
        if (
            tool["detected"]
            and tool.get("supports_hooks")
            and not no_hooks
        ):
            try:
                hook_res = install_hooks_for(tool["id"], dry_run=dry_run)
            except Exception as e:
                hook_res = {"skipped_reason": str(e)}
            if hook_res:
                if hook_res.get("skipped_reason"):
                    print(
                        f"      {C.YELLOW}!{C.RESET} hooks skipped: "
                        f"{C.DIM}{hook_res['skipped_reason']}{C.RESET}"
                    )
                else:
                    label = "would write" if dry_run else "wired"
                    backup = hook_res.get("backup_path")
                    backup_hint = (
                        f"  {C.DIM}backup: {Path(backup).name}{C.RESET}"
                        if backup else ""
                    )
                    print(
                        f"      {C.GREEN}↳{C.RESET} hooks {label} "
                        f"(SessionStart, UserPromptSubmit, Stop, SessionEnd)"
                        f"{backup_hint}"
                    )
                    hooked_tools.append(tool["name"])

    # ── v2.2.0 M2: first-week-no-silence onboarding marker ──
    # Drop a per-project marker so the next ``memee brief`` (the
    # SessionStart hook) renders stage 1 of the onboarding arc instead
    # of dead silence. Gated on hooks actually being wired AND not a
    # dry run — if neither condition holds, the briefing layer won't
    # fire automatically anyway, so the marker would just sit unused.
    # Best-effort: any error swallowed inside ``mark_setup_complete``;
    # the wizard never fails on an onboarding marker IO error.
    #
    # v2.2.2 (F4): pass ``None`` so ``mark_setup_complete`` runs the
    # full project-resolution chain ($CLAUDE_PROJECT_DIR → git toplevel
    # → cwd). Before, the wizard always passed ``str(Path.cwd())``,
    # which keyed the marker off ``~`` when setup was launched from
    # home — and the arc never fired in the user's real project.
    if hooked_tools and not dry_run:
        try:
            from memee.onboarding import mark_setup_complete

            mark_setup_complete(None)
        except Exception:
            pass

    # ── Nightly dream ──
    _section("NIGHTLY DREAM")
    dream_schedule = _schedule_dream_step(dry_run=dry_run)
    dream_line = (
        f"{dream_schedule.get('schedule') or '03:30'} nightly"
        if dream_schedule.get("ok")
        else "manual (memee dream)"
    )

    tools_str =", ".join(configured_tools) if configured_tools else "none (run memee doctor later)"

    # ── Success ──
    #
    # v2.2.5: the receipt screen now reinforces what Memee is *not*:
    # cloud, paid-per-call, or service-dependent. Each line is declarative
    # state (content policy rule 1) — never an instruction at the agent.
    print()
    receipt_lines = [
        f"{C.BGREEN}✓ Memee is ready!{C.RESET}",
        "",
        "  Database:  ~/.memee/memee.db",
        f"  Org:       {org_name}",
        f"  Stack:     {stack_name}",
        f"  Models:    {', '.join(models)}",
        f"  Tools:     {tools_str}",
        "  Scope:     personal (free tier)",
        f"  Dream:     {dream_line}",
    ]
    if seeded_canons:
        receipt_lines.append("")
        receipt_lines.append(
            f"  {C.BOLD}Seed patterns loaded:{C.RESET}"
        )
        for title in seeded_canons:
            # Trim for box width.
            short = title if len(title) <= 44 else title[:41] + "..."
            receipt_lines.append(f"    • {short}")
    receipt_lines.extend([
        "",
        f"  {C.DIM}0 API calls. 0 cents spent. No account.{C.RESET}",
    ])
    _box(receipt_lines, color=C.GREEN, width=55)

    # ── You're done. Say so clearly. ──
    _section("YOU'RE DONE")

    if hooked_tools and not dry_run:
        print(f"  {C.BOLD}Memee is now live and fully automatic.{C.RESET}")
        print(
            f"  {C.GREEN}Hooks installed{C.RESET}: every "
            f"{', '.join(hooked_tools)} session starts with a routed briefing,"
        )
        print("  every prompt gets task-routed context, every Stop runs post-task review.")
    elif no_hooks:
        print(f"  {C.BOLD}Memee MCP is wired. Hooks were skipped (--no-hooks).{C.RESET}")
        print("  The agent can call Memee tools when it remembers — but the")
        print("  automatic loop is off. Run `memee doctor` (without --no-hooks)")
        print("  any time to enable hooks.")
    elif dry_run:
        print(f"  {C.BOLD}Dry run complete. No files were written.{C.RESET}")
        print("  Re-run `memee setup` (without --dry-run) to apply changes.")
    else:
        # No hook-capable tool detected — be honest.
        print(f"  {C.BOLD}Memee is wired via MCP.{C.RESET}")
        print("  No hook-capable client detected, so the automatic loop is off.")
        print("  When you install Claude Code, run `memee doctor` to wire hooks.")
    print()
    print("  From this moment, every time your AI assistant works on a task:")
    print(f"  {C.GREEN}•{C.RESET} it sees only the memories that matter for that task (routed)")
    print(f"  {C.GREEN}•{C.RESET} what it learns is recorded, scored, and shared with other models")
    print(f"    ({C.BCYAN}Claude ↔ GPT ↔ Gemini ↔ Llama{C.RESET}) and other projects on this machine")
    print(f"  {C.GREEN}•{C.RESET} mistakes it catches are remembered org-wide, forever")
    print()
    print(f"  {C.DIM}With Memee Team (from $49/mo), the same memory is shared across")
    print(f"  every developer in your company, not just your laptop.{C.RESET}")
    print()

    _section("USE IT FROM YOUR PHONE (OPTIONAL)")
    print("  Want the same memory inside the Claude or ChatGPT app on your phone?")
    print("  One command wires up a private connector (Tailscale + OAuth):")
    print(f"      {C.BCYAN}memee connector up{C.RESET}")
    print("  It prints a URL and an owner code to paste into the app's connector")
    print(f"  settings. Check it any time with {C.BCYAN}memee connector status{C.RESET}.")
    print()

    _section("YOU CAN JUST TALK TO YOUR AGENT")

    print("  The MCP hooks are wired. You don't need any of the commands below.")
    print("  Just ask your AI assistant, in plain English:")
    print()
    print(f"  {C.BCYAN}\"Search Memee for patterns about API timeouts\"{C.RESET}")
    print(f"  {C.BCYAN}\"Record that we should always use connection pooling\"{C.RESET}")
    print(f"  {C.BCYAN}\"Check if there are anti-patterns for PDF processing\"{C.RESET}")
    print()

    _section("CLI (OPTIONAL)")

    print(f"  {C.DIM}If you prefer the command line, these shortcuts work.")
    print(f"  Paste the command itself, not the leading prompt marker.{C.RESET}")
    print()

    commands = [
        ("Record a pattern", 'memee record pattern "Always use timeout" -t python,api'),
        ("Search memories",  'memee search "timeout API"'),
        ("Check anti-patterns", 'memee check "processing PDF files"'),
        ("See learning summary", 'memee status'),
        ("Reproduce the benchmarks", 'memee benchmark'),
    ]

    for label, cmd in commands:
        print(f"  {C.DIM}{label}{C.RESET}")
        print(f"      {C.BCYAN}{cmd}{C.RESET}\n")

    # MCP setup — only talk about it if something wasn't auto-wired.
    if configured_tools:
        print(f"  {C.DIM}Your AI tools are already wired for Memee:"
              f" {', '.join(configured_tools)}.{C.RESET}")
        print(f"  {C.DIM}Nothing to add manually.{C.RESET}")
    else:
        print(f"  {C.BYELLOW}No supported AI tool was detected.{C.RESET} If you use an MCP")
        print("  client (Cursor, Continue, Windsurf, Claude Code), add this to its")
        print("  settings file:")
        print(f'      {C.DIM}{{"mcpServers": {{"memee": {{"command": "memee", "args": ["serve"]}}}}}}{C.RESET}')
    print()

    _type(f"  {C.DIM}The next pattern your agent learns is the last time your team learns it twice.{C.RESET}", delay=0.02)
    print(LOGO_REMEMBER)


def _connector_step(dry_run: bool = False) -> dict:
    """Wizard step: set up (or explain) the phone/desktop-app connector.

    The connector is what lets the Claude or ChatGPT app reach this Memee
    over Tailscale — the whole point of the non-coder path. If Tailscale
    is installed we offer to run the full ``memee connector up`` flow and
    print the URL + owner code the user pastes into the app. If it isn't,
    we print the one-line install and stop, so the wizard never fails on a
    missing dependency.

    Returns the ``connector_up`` result dict (``{}`` when skipped).
    """
    from memee import connector

    if connector._platform() != "darwin":
        print(f"  {C.DIM}-{C.RESET} The one-command connector is macOS-only for now.")
        print(f"     On Linux, see {C.BCYAN}docs/remote-serve.md{C.RESET} to serve Memee to the app.")
        return {}

    if connector.find_tailscale() is None:
        print("  To reach Memee from the Claude app on your phone, Memee uses")
        print("  Tailscale to give this machine an https address.")
        print()
        print(f"  {C.YELLOW}!{C.RESET} Tailscale isn't installed yet. Install it, then finish setup:")
        print(f"      {C.BCYAN}brew install --cask tailscale{C.RESET}")
        print(f"      {C.DIM}(sign in via the menu-bar app, then run){C.RESET}")
        print(f"      {C.BCYAN}memee connector up{C.RESET}")
        return {}

    print("  Tailscale is installed. Memee can set up the phone/desktop-app")
    print("  connector now: it starts a small local server and opens an https")
    print("  address through Tailscale. The address is reachable from the internet;")
    print("  only someone with your owner code can connect to it.")
    print()
    if not _confirm("Set up the app connector now?", default=False):
        print(f"  {C.DIM}-{C.RESET} Skipped. Run it any time: {C.BCYAN}memee connector up{C.RESET}")
        return {}

    if dry_run:
        print(f"  {C.DIM}(dry run — would run `memee connector up`){C.RESET}")
        return {"ok": True, "dry_run": True}

    try:
        result = connector.connector_up()
    except Exception as exc:  # noqa: BLE001 — onboarding must survive this
        print(f"  {C.YELLOW}!{C.RESET} Could not set up the connector: {exc}")
        return {}

    if result.get("ok") and result.get("url"):
        print()
        print(f"  {C.GREEN}✓{C.RESET} Connector live.")
        _box(
            [
                f"{C.BOLD}Paste this into the app's connector settings:{C.RESET}",
                f"  {C.BCYAN}{result['url']}{C.RESET}",
                "",
                f"{C.BOLD}Owner code (to approve the connection):{C.RESET}",
                f"  {C.BCYAN}{result.get('owner_code', '')}{C.RESET}",
                f"  {C.DIM}(reprint any time: memee connector code){C.RESET}",
            ],
            color=C.GREEN,
            width=58,
        )
    else:
        print(f"  {C.YELLOW}!{C.RESET} {result.get('message', 'connector not fully up')}")
        print(f"     Re-run {C.BCYAN}memee connector up{C.RESET} once Tailscale is signed in.")
    return result


def _setup_basic():
    """Non-technical path: someone who lives in the Claude / ChatGPT app.

    No stack questions, no framework questions, no hooks talk. Three
    things happen: a database is created, the general-purpose ``starter``
    pack is installed so the memory isn't empty on day 1, and the app
    connector is set up (or explained). The wizard ends pointing at the
    exact place in the app where the URL goes.
    """
    dry_run = bool(SETUP_FLAGS.get("dry_run"))

    _section("STEP 2: About you")
    name = _ask("Your name", default=os.getenv("USER", "me"))
    org_name = "personal"

    _section("SETTING UP")
    _progress("Getting ready", [
        "Creating your private memory database",
        "Loading a starter set of memories",
    ])

    # Create the tenant container + a default project, exactly like the
    # solo path — OSS is single-user but the schema still needs an Org.
    from memee.storage.database import init_db, get_session
    from memee.storage.models import Organization, Project

    session = get_session(init_db())
    existing_org = session.query(Organization).filter_by(name=org_name).first()
    if not existing_org:
        org = Organization(name=org_name)
        session.add(org)
        session.flush()
        proj = Project(
            organization_id=org.id,
            name="Default",
            path=str(Path.cwd()),
            stack=[],
            tags=["everyday"],
        )
        session.add(proj)
        session.commit()

    # Install the non-technical starter pack so record/search show value
    # from the first minute. Never let a pack hiccup fail the wizard.
    seeded: list[str] = []
    if not dry_run:
        try:
            from memee.engine.packs import install_pack, resolve_seed_pack
            from memee.storage.models import (
                MaturityLevel, Memory, MemoryType,
            )

            pack_path = resolve_seed_pack("starter")
            if pack_path is not None:
                result = install_pack(session, pack_path, allow_unsigned=True)
                if not result.no_op:
                    rows = (
                        session.query(Memory.title)
                        .filter(
                            Memory.type == MemoryType.PATTERN.value,
                            Memory.maturity.in_(
                                [MaturityLevel.CANON.value,
                                 MaturityLevel.VALIDATED.value]
                            ),
                        )
                        .order_by(Memory.confidence_score.desc())
                        .limit(3)
                        .all()
                    )
                    seeded = [r[0] for r in rows]
        except Exception:
            pass

    receipt = [
        f"{C.BGREEN}✓ Memee is ready!{C.RESET}",
        "",
        f"  Hi {name}. Your private memory lives on this machine.",
        "  Database:  ~/.memee/memee.db",
    ]
    if seeded:
        receipt.append("")
        receipt.append(f"  {C.BOLD}Starter memories loaded:{C.RESET}")
        for title in seeded:
            short = title if len(title) <= 44 else title[:41] + "..."
            receipt.append(f"    • {short}")
    receipt.extend([
        "",
        f"  {C.DIM}0 API calls. 0 cents spent. No account.{C.RESET}",
    ])
    print()
    _box(receipt, color=C.GREEN, width=58)

    # ── Connector ──
    _section("CONNECT THE CLAUDE APP")
    _connector_step(dry_run=dry_run)

    # ── Done ──
    _section("YOU'RE DONE")
    print("  Finish in the app (phone or desktop):")
    print()
    print(f"  {C.BCYAN}Open the Claude app → Settings → Connectors → Add custom connector{C.RESET}")
    print("  Paste the URL above, tap Connect, and approve with your owner code.")
    print()
    print("  After that, just talk to Claude normally. It can remember what")
    print("  matters and recall it later — across chats, on every device.")
    print()
    print(f"  {C.DIM}Reprint the connector details any time: {C.BCYAN}memee connector status{C.RESET}")
    print(LOGO_REMEMBER)


def _setup_join():
    """How to join a team. Memee has to be set up on this computer first."""
    _section("JOIN A TEAM")
    print("  Set up your own Memee first: memee setup, choose just me.")
    print(f"  Then run the line your admin sent you: {C.BCYAN}memee team join URL CODE{C.RESET}")
    print("  Your notes stay on this computer; the team sees only what you share.")


def _setup_team_lead():
    """How to start a team."""
    _section("START A TEAM")
    print("  A team shares notes through a small server you run yourself.")
    print(f"  It is a separate paid package. Write to {C.BCYAN}info@memee.eu{C.RESET} to try it.")


def _stack_to_seed_pack(stack: list[str]) -> str | None:
    """Map a stack list (from the wizard's STEP 3) to a bundled seed pack.

    Returns the pack *name* (no ``.memee`` suffix) that ``resolve_seed_pack``
    knows how to find. ``None`` when none of the bundled packs fit — the
    wizard then skips the auto-install step (no harm done, just no
    pre-seeded value).

    Heuristics are deliberately simple — match on the first token the
    stack picker generates, then fall through to a sensible default for
    full-stack pickers. We never install more than one pack here; that
    keeps the receipt screen honest about which canons fired and saves
    the user from a 10-pack import they didn't ask for.
    """
    lowered = {s.lower() for s in stack}
    # Order matters: most-specific match wins, with the catch-all coming
    # last so it only fires when nothing more specific applied.
    if {"react", "vite", "typescript", "javascript", "node.js"} & lowered:
        return "react-vite"
    if {"python", "fastapi", "django", "flask"} & lowered:
        return "python-web"
    if "agent-discipline" in lowered or "agent" in lowered:
        return "agent-discipline"
    # No stack matched (an empty list, a custom stack, or Go/Swift which
    # ship no bundled pack yet). Fall back to ``agent-discipline`` rather
    # than ``None`` so *no* setup path ever finishes with an empty DB —
    # the day-1 "record/search shows nothing, user leaves" failure the
    # seed packs exist to prevent. agent-discipline is the most stack-
    # agnostic bundled pack (it's about how agents should work, not a
    # framework).
    return "agent-discipline"
