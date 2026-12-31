"""Menubar miniapp — macOS-first via ``rumps``.

A *watching* surface only: read-only popover that reflects the latest
hook activity from ``~/.memee/state.json``. No write capability — all
records go through the CLI / MCP / hook path. Surface design lifted
from the autoresearch on presence/liveness (Tailscale + 1Password +
Cron menubar conventions): four data lines, three actions, one quit.

The app is opt-in: ``memee bar start`` runs it foreground;
``memee bar install`` writes a LaunchAgent plist so it autostarts on
login. Quit through the menu (or ``launchctl unload``) tears it down.

Why rumps: tiny, dependency on stdlib + pyobjc (already required for
any macOS-native Python tray). pystray covers Linux/Windows in a
follow-up; the v2.3.0 ship is mac-only to keep the surface tight.

The popover refreshes on file-change via ``watchdog`` (FSEvents on
macOS) and as a 60-second timer fallback for clocks-and-counts that
don't change just because state.json was written. Polling SQLite is
explicitly avoided — WAL mutates the ``-wal`` / ``-shm`` companion
files on every read, which would fire the file watcher continuously.
"""

from __future__ import annotations

import io
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from memee.bar.state import read_state, state_path

logger = logging.getLogger(__name__)


# ── Pretty-printing ─────────────────────────────────────────────────


def _relative_time(iso_ts: str | None) -> str:
    """Format an ISO-8601 timestamp as "Xs/m/h/d ago".

    Robust to missing timezone, broken parses, future timestamps (NTP
    drift). Returns "—" when the input can't be parsed.
    """
    if not iso_ts:
        return "—"
    try:
        ts = datetime.fromisoformat(iso_ts)
    except ValueError:
        return "—"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - ts
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "just now"
    if seconds < 60:
        return f"{seconds}s ago"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    return f"{days}d ago"


def render_menu_strings(state: dict[str, Any]) -> dict[str, str]:
    """Build the strings the popover shows, from the parsed state file.

    Returns a dict of menu-item labels:

      * ``title``           — the bar item itself when text mode is on
      * ``status``          — coloured-dot summary, systemctl-shaped
      * ``last_brief``      — "last brief: 'task' (5s ago)"
      * ``last_learn``      — "last learn: success (2m ago)"
      * ``totals``          — "47 memories · 13 canon · 3 critical"
      * ``impact``          — "3 mistakes avoided · 42 patterns applied"
                              ("" when there's no signal — earned silence)
      * ``update``          — "↑ v2.4.4 available — pipx upgrade memee"
                              ("" when up to date or check unavailable)

    Pure function — no side effects, easy to test.
    """
    totals = state.get("totals") or {}
    last_brief = state.get("last_brief") or {}
    last_learn = state.get("last_learn") or {}
    impact = state.get("impact") or {}
    update = state.get("update") or {}

    canon = totals.get("canon") or 0
    validated = totals.get("validated") or 0
    crits = totals.get("critical_warnings") or 0

    brief_ts = last_brief.get("ts")
    learn_ts = last_learn.get("ts")
    most_recent_ts = brief_ts if (
        not learn_ts or (brief_ts and brief_ts > learn_ts)
    ) else learn_ts

    # v2.4.4 impact line. Earned-silence: empty string when there's no
    # signal, so the renderer can hide the row entirely. Order chosen
    # so the "hard, evidence-backed" counter (mistakes_avoided) lands
    # first — it's the strictest claim Memee makes about itself.
    mistakes_avoided = int(impact.get("mistakes_avoided") or 0)
    patterns_applied = int(impact.get("patterns_applied") or 0)
    canon_growth_7d = int(impact.get("canon_growth_7d") or 0)
    impact_parts: list[str] = []
    if mistakes_avoided > 0:
        impact_parts.append(f"{mistakes_avoided} mistake{'s' if mistakes_avoided != 1 else ''} avoided")
    if patterns_applied > 0:
        impact_parts.append(f"{patterns_applied} pattern{'s' if patterns_applied != 1 else ''} applied")
    if canon_growth_7d > 0:
        impact_parts.append(f"+{canon_growth_7d} canon this week")
    impact_line = (
        "How Memee helped (7d): " + " · ".join(impact_parts)
        if impact_parts else ""
    )

    # v2.4.4 update notice. Empty when up to date so the renderer can
    # hide the row. Pull-only — `update_check.check()` is cached TTL
    # 24h so this is a cheap dict lookup most of the time.
    update_available = bool(update.get("available"))
    latest = update.get("latest") or ""
    current = update.get("current") or ""
    update_line = (
        f"↑ v{latest} available — pipx upgrade memee"
        if update_available and latest and latest != current else ""
    )

    return {
        "title": "Memee",
        "status": (
            f"● active · last {_relative_time(most_recent_ts)}"
            if most_recent_ts else "● standby · no activity yet"
        ),
        "last_brief": (
            f"Last brief: {(last_brief.get('task') or 'no task').strip() or 'no task'}"
            f" ({_relative_time(brief_ts)})"
            if brief_ts else "Last brief: —"
        ),
        "last_learn": (
            f"Last learn: {last_learn.get('outcome') or 'auto'}"
            f" ({_relative_time(learn_ts)})"
            if learn_ts else "Last learn: —"
        ),
        "totals": (
            f"{canon + validated} memories · {canon} canon · {crits} critical"
            if (canon or validated or crits)
            else "memee.db empty — run `memee pack install`"
        ),
        "impact": impact_line,
        "update": update_line,
    }


# ── Connector surface (v2.4.19) ─────────────────────────────────────


def connector_status_line(status: dict[str, Any]) -> str:
    """One menu label for the remote connector, from a status dict.

    Pure — takes the dict :func:`memee.connector.connector_status` returns
    so it's trivially testable. A live connector shows its paste URL; an
    off / unsupported one says so plainly. Never raises.
    """
    if not status or not status.get("supported", True):
        return "Connector: — (macOS only)"
    if not status.get("installed"):
        return "Connector: ○ off"
    url = status.get("url") or ""
    live = status.get("loaded") and status.get("funnel")
    dot = "●" if live else "◐"
    state = "live" if live else "starting"
    return f"Connector: {dot} {state}" + (f" · {url}" if url else "")


def _read_connector_status() -> dict[str, Any]:
    """Fetch connector status, fenced so the menubar never crashes on it."""
    try:
        from memee.connector import connector_status
        return connector_status()
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("bar.connector_status: %s", e)
        return {}


def _copy_to_clipboard(text: str) -> bool:
    """Put ``text`` on the clipboard (``pbcopy`` on macOS). Returns success."""
    if not text:
        return False
    try:
        if sys.platform == "darwin":
            proc = subprocess.Popen(["pbcopy"], stdin=subprocess.PIPE)
            proc.communicate(text.encode("utf-8"))
            return proc.returncode == 0
        if sys.platform.startswith("linux"):
            proc = subprocess.Popen(
                ["xclip", "-selection", "clipboard"], stdin=subprocess.PIPE
            )
            proc.communicate(text.encode("utf-8"))
            return proc.returncode == 0
    except OSError as e:
        logger.debug("bar.clipboard: %s", e)
    return False


def _notify(title: str, message: str) -> None:
    """Best-effort macOS notification. No-op if rumps/Notification Center
    isn't available (a plain interpreter without a bundle can't post one)."""
    try:
        import rumps

        rumps.notification("Memee", title, message)
    except Exception:  # pragma: no cover - GUI dependent
        logger.debug("bar.notify: %s / %s", title, message)


def render_qr_text(url: str) -> str:
    """An ASCII QR code for ``url`` — or a graceful text fallback.

    Uses the pure-python ``qrcode`` package when it's installed (it's in
    the ``[bar]`` extra). When it isn't, degrades to just the URL, so
    "Show QR" always shows *something* usable rather than erroring.
    """
    if not url:
        return ""
    try:
        import qrcode  # type: ignore

        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make(fit=True)
        buf = io.StringIO()
        qr.print_ascii(out=buf, invert=True)
        return f"{buf.getvalue()}\n{url}"
    except Exception:
        # qrcode not installed, or a render error — the URL is the payload
        # that matters; a phone can still be pointed at it by hand.
        return (
            f"{url}\n\n(Install the QR extra for a scannable code: "
            "pipx install --force 'memee[bar]')"
        )


def bar_status_lines() -> list[str]:
    """Plain-text status for ``memee bar status`` — no GUI required.

    Combines the same strings the popover shows (:func:`render_menu_strings`)
    with a live connector line, so a user can check the bar's state from a
    terminal even on a headless box. This is the logic behind the
    ``memee bar status`` CLI command.
    """
    try:
        strings = render_menu_strings(read_state())
    except Exception:
        strings = {}
    lines = [
        "Memee menubar status",
        f"  {strings.get('status', '● standby')}",
        f"  {strings.get('totals', 'memee.db empty')}",
        f"  {strings.get('last_brief', 'Last brief: —')}",
        f"  {strings.get('last_learn', 'Last learn: —')}",
        f"  {connector_status_line(_read_connector_status())}",
    ]
    # Edition + realm + sharing (F3) — read once, on demand, fenced so a
    # missing DB never breaks the terminal status. Mirrors the GUI hub.
    lines.extend(_hub_status_lines())
    impact = strings.get("impact")
    if impact:
        lines.append(f"  {impact}")
    return lines


# ── Memory hub surface (F3) ─────────────────────────────────────────
#
# The desktop memory hub extends the "watching" popover into the one GUI a
# non-technical user ever sees. Every datum below is read *on demand* through
# the engine API (never a polling loop over SQLite — that would retrigger the
# state-file watcher, since the DB lives in the same ~/.memee dir). All logic
# lives in pure helpers that take a ``session``; the rumps menu is a thin shell
# over them (built in ``_build_app`` where rumps is importable, so untested by
# the headless suite — exactly like the connector surface).


def _hub_session():
    """Open a short-lived DB session for an on-demand hub read. None on failure.

    Callers MUST ``close()`` it. Fenced so the menubar never crashes when the
    DB is absent / mid-migration. Not called from the 60 s timer — only at
    startup and after a user action, honouring "read on demand, not in a loop".
    """
    try:
        from memee.storage.brains import ensure_brain
        from memee.storage.database import get_session, init_db

        session = get_session(init_db())
        try:
            ensure_brain(session, os.environ.get("MEMEE_BRAIN", "default"))
        except Exception:  # pragma: no cover - defensive
            pass
        return session
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("bar.hub_session: %s", e)
        return None


def _edition_and_personal(session) -> tuple[str, bool]:
    """(edition, personal_realm_allowed) for the active brain. Never raises.

    Personal is allowed by default in the personal edition; in Pro it is OFF
    org-wide unless the brain policy *explicitly* re-lists ``personal`` in
    ``allowed_realms`` (an admin opt-in that stays private to the employee).
    """
    from memee.engine.realm_filter import REALM_PERSONAL

    edition = "personal"
    personal_allowed = True
    try:
        from memee.edition import PRO, current_edition
        from memee.storage.models import Brain, current_brain_id

        edition = current_edition(session)
        stored = {}
        try:
            brain = session.get(Brain, current_brain_id())
            stored = dict(getattr(brain, "policy", None) or {})
        except Exception:  # pragma: no cover - defensive
            stored = {}
        if edition == PRO:
            stored_allowed = stored.get("allowed_realms")
            personal_allowed = bool(stored_allowed) and REALM_PERSONAL in stored_allowed
        else:
            from memee.storage.realms import current_brain_policy

            allowed = current_brain_policy(session).get("allowed_realms") or []
            personal_allowed = REALM_PERSONAL in allowed
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("bar._edition_and_personal: %s", e)
    return edition, personal_allowed


def hub_realm_summary(session) -> dict[str, Any]:
    """Memory counts per realm + edition for the active brain. Never raises.

    Returns ``{"professional", "personal", "project", "total", "edition",
    "personal_allowed"}``. A NULL realm (legacy row) counts as professional,
    matching the F1 default. Brain-scoped like every other read.
    """
    from memee.engine.realm_filter import (
        REALM_PERSONAL,
        REALM_PROFESSIONAL,
        REALM_PROJECT,
    )

    counts = {REALM_PROFESSIONAL: 0, REALM_PERSONAL: 0, REALM_PROJECT: 0}
    try:
        from sqlalchemy import func

        from memee.storage.brains import brain_clause
        from memee.storage.models import Memory

        rows = (
            session.query(Memory.realm, func.count(Memory.id))
            .filter(brain_clause())
            .group_by(Memory.realm)
            .all()
        )
        for realm, n in rows:
            key = realm or REALM_PROFESSIONAL
            counts[key] = counts.get(key, 0) + int(n)
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("bar.hub_realm_summary: %s", e)

    edition, personal_allowed = _edition_and_personal(session)
    professional = counts.get(REALM_PROFESSIONAL, 0)
    personal = counts.get(REALM_PERSONAL, 0)
    project = counts.get(REALM_PROJECT, 0)
    return {
        "professional": professional,
        "personal": personal,
        "project": project,
        "total": professional + personal + project,
        "edition": edition,
        "personal_allowed": personal_allowed,
    }


def hub_realm_line(summary: dict[str, Any]) -> str:
    """One menu label: "Memory: N professional · M personal · K project".

    Earned silence: returns "" when the brain holds no memories, so the
    renderer hides the row on a fresh install.
    """
    if not summary or int(summary.get("total") or 0) <= 0:
        return ""
    return (
        f"Memory: {summary['professional']} professional"
        f" · {summary['personal']} personal"
        f" · {summary['project']} project"
    )


def hub_profile_lines(session, *, limit: int = 8) -> list[str]:
    """Profile facts as menu labels ("topic: content"), pinned first. [] if none.

    Empty list is the earned-silence signal — the menu hides the "What Memee
    remembers about you" section when the profile is empty.
    """
    try:
        from memee.engine.profile import get_profile

        facts = get_profile(session)
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("bar.hub_profile_lines: %s", e)
        return []
    lines: list[str] = []
    for fact in facts[: max(1, limit)]:
        content = (fact.content or "").strip().replace("\n", " ")
        if len(content) > 60:
            content = content[:57].rstrip() + "…"
        pin = "📌 " if getattr(fact, "pinned", False) else ""
        lines.append(f"{pin}{fact.topic}: {content}")
    return lines


def hub_recent_episodes(session, *, limit: int = 5) -> list[str]:
    """Recent episodes as menu labels ("title (2h ago)"). [] when none.

    Respects the brain sharing policy via ``episodes.timeline`` — personal
    episodes stay out unless the policy opts them in. Empty list → earned
    silence (the "Recent activity" section is hidden).
    """
    try:
        from memee.engine.episodes import timeline

        episodes = timeline(session, limit=max(1, limit))
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("bar.hub_recent_episodes: %s", e)
        return []
    out: list[str] = []
    for ep in episodes:
        ts = ep.occurred_at.isoformat() if getattr(ep, "occurred_at", None) else None
        title = (ep.title or "").strip().replace("\n", " ")
        if len(title) > 48:
            title = title[:45].rstrip() + "…"
        out.append(f"{title} ({_relative_time(ts)})")
    return out


def hub_sharing_snapshot(session) -> dict[str, Any]:
    """State for the personal-sharing toggle: edition, allowed, current on/off."""
    edition, personal_allowed = _edition_and_personal(session)
    sharing_on = False
    try:
        from memee.engine.realm_filter import REALM_PERSONAL
        from memee.storage.realms import current_brain_policy

        sharing = current_brain_policy(session).get("sharing") or {}
        sharing_on = bool(sharing.get(REALM_PERSONAL, False))
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("bar.hub_sharing_snapshot: %s", e)
    return {
        "edition": edition,
        "personal_allowed": personal_allowed,
        "sharing_on": sharing_on,
    }


def hub_sharing_line(snapshot: dict[str, Any]) -> str:
    """Menu label for the sharing toggle. Pro-disabled → an org-policy note."""
    if not (snapshot or {}).get("personal_allowed"):
        return "Share personal memory: disabled by org policy"
    on = bool((snapshot or {}).get("sharing_on"))
    return "Share personal memory across agents: " + ("ON" if on else "OFF")


def hub_set_personal_sharing(session, on: bool) -> bool:
    """Write ``sharing.personal`` on the active brain's policy. Returns new state.

    A no-op that returns the current state when the personal realm is disabled
    by org policy (Pro) — the toggle must never override the org switch. Writes
    through the storage layer (Brain.policy), never the CLI.
    """
    snapshot = hub_sharing_snapshot(session)
    if not snapshot.get("personal_allowed"):
        return bool(snapshot.get("sharing_on"))
    try:
        from memee.engine.realm_filter import REALM_PERSONAL
        from memee.storage.brains import ensure_brain
        from memee.storage.models import Brain, current_brain_id

        ensure_brain(session, os.environ.get("MEMEE_BRAIN", "default"))
        brain = session.get(Brain, current_brain_id())
        policy = dict(getattr(brain, "policy", None) or {})
        sharing = dict(policy.get("sharing") or {})
        sharing[REALM_PERSONAL] = bool(on)
        policy["sharing"] = sharing
        brain.policy = policy
        session.commit()
        return bool(on)
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("bar.hub_set_personal_sharing: %s", e)
        try:
            session.rollback()
        except Exception:
            pass
        return bool(snapshot.get("sharing_on"))


def parse_profile_input(text: str | None) -> tuple[str, str] | None:
    """Parse the "Edit profile…" window text into ``(topic, content)`` or None.

    Accepts ``topic = content``, ``topic: content``, or a first line topic with
    the content on following lines. Returns None when either half is empty, so
    the caller can leave the profile untouched instead of storing garbage.
    """
    if not text:
        return None
    raw = text.strip()
    if not raw:
        return None
    first, _, rest = raw.partition("\n")
    topic: str | None = None
    content: str | None = None
    for sep in ("=", ":"):
        if sep in first:
            head, _, tail = first.partition(sep)
            topic = head.strip()
            tail = tail.strip()
            extra = rest.strip()
            content = (f"{tail}\n{extra}".strip() if extra else tail).strip()
            break
    if topic is None:
        topic = first.strip()
        content = rest.strip()
    if not topic or not content:
        return None
    return topic, content


def _hub_status_lines() -> list[str]:
    """Edition / realm / sharing lines for ``memee bar status``. [] on failure.

    Opens one short-lived session (fenced) so the terminal status mirrors the
    GUI hub. Realm line obeys earned silence (hidden when the brain is empty).
    """
    session = _hub_session()
    if session is None:
        return []
    try:
        summary = hub_realm_summary(session)
        lines = [f"  Edition: {summary.get('edition', 'personal')}"]
        realm_line = hub_realm_line(summary)
        if realm_line:
            lines.append(f"  {realm_line}")
        lines.append(f"  {hub_sharing_line(hub_sharing_snapshot(session))}")
        return lines
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("bar._hub_status_lines: %s", e)
        return []
    finally:
        try:
            session.close()
        except Exception:  # pragma: no cover - defensive
            pass


# ── Actions ─────────────────────────────────────────────────────────


def _open_in_default_app(path: Path | str) -> bool:
    """``open <path>`` on macOS; ``xdg-open`` on Linux. Returns success."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        elif sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", str(path)])
        else:
            return False
        return True
    except OSError as e:
        logger.debug("bar.open: %s", e)
        return False


def _spawn_dream() -> None:
    """Run ``memee dream`` detached. Output goes to a log under the
    Memee home so a curious user can `tail` it; the miniapp returns
    immediately so the menubar stays responsive."""
    home = Path(os.environ.get("MEMEE_HOME", str(Path.home() / ".memee")))
    log_path = home / "bar-dream.log"
    try:
        from memee.perms import touch_private

        touch_private(log_path)  # created 0600, like every Memee log
        with log_path.open("ab") as fh:
            subprocess.Popen(
                ["memee", "dream"],
                stdout=fh, stderr=fh, stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
    except OSError as e:
        logger.debug("bar.dream: %s", e)


def _resolve_last_brief_artifact() -> Path | None:
    """Find a file the user can open to inspect "the last brief".

    v2.4.1: prefer the most recent file under
    ``~/.memee/briefs/`` (per-brief archive written by every
    successful ``memee brief``). Falls back to ``state.json`` if the
    archive directory is empty (e.g. ``MEMEE_NO_BRIEF_ARCHIVE=1`` is
    set, or the hook hasn't fired since the upgrade).
    """
    try:
        from memee.bar.briefs import latest_brief
        archived = latest_brief()
        if archived is not None:
            return archived
    except Exception:
        pass
    path = Path(str(state_path()))
    return path if path.exists() else None


# ── App ─────────────────────────────────────────────────────────────


def _build_app():
    """Construct the rumps.App + its menu structure.

    Factored out so tests can exercise the menu wiring without actually
    starting the run loop (which would block forever and need a real
    macOS GUI).
    """
    import rumps  # noqa: F401 — imported only when the app actually runs

    class MemeeBarApp(rumps.App):
        def __init__(self) -> None:
            super().__init__(
                "Memee",
                title="●",
                quit_button=None,  # We supply our own "Quit Memee bar".
            )
            # v2.6.1 — menu redesigned around what a *person* does, not what the
            # engine stores. A menubar dropdown is a status + quick-action
            # surface (like Dropbox / 1Password), NOT where you browse memory.
            # So: one plain status line, then only actions that DO something in
            # plain language, then Quit. Every top-level item is clickable — no
            # grey info rows, no jargon (dream / canon / realm / owner code /
            # brief / impact never appear at the top level). Rich browsing/
            # editing belongs in the app window (native, next phase).
            #
            # References kept in dicts so refresh()/refresh_hub() update by
            # reference — no title-walking, no index drift.
            self._info: dict[str, Any] = {
                "update": rumps.MenuItem("Update available — get it", callback=self.on_open_update),
                # Plain status headline. Clicking re-checks / opens nothing
                # destructive; kept clickable so it isn't greyed.
                "header": rumps.MenuItem("Memee is on", callback=self.on_refresh_click),
            }
            self._hub_items: dict[str, Any] = {
                # Primary action: make Memee useful by connecting an AI app.
                "connect": rumps.MenuItem("Connect an AI app…"),
                "conn_copy": rumps.MenuItem("Copy connection link", callback=self.on_copy_connector_url),
                "conn_qr": rumps.MenuItem("Show QR code", callback=self.on_show_qr),
                "conn_code": rumps.MenuItem("Copy setup code", callback=self.on_copy_owner_code),
                # Memory, in plain terms.
                "tell": rumps.MenuItem("Tell Memee about you…", callback=self.on_edit_profile),
                "remembers": rumps.MenuItem("What Memee remembers"),  # submenu, filled on demand
                "sharing": rumps.MenuItem(
                    "Share personal memory with apps", callback=self.on_toggle_sharing
                ),
            }

            # "Connect an AI app…" ▸ — the three ways to hand the link to a client.
            conn = self._hub_items["connect"]
            conn.add(self._hub_items["conn_copy"])
            conn.add(self._hub_items["conn_qr"])
            conn.add(self._hub_items["conn_code"])

            self.menu = [
                self._info["update"],
                None,
                self._info["header"],
                None,
                self._hub_items["connect"],
                self._hub_items["tell"],
                self._hub_items["remembers"],
                self._hub_items["sharing"],
                None,
                rumps.MenuItem("Quit Memee", callback=rumps.quit_application),
            ]
            #: Cached connector status, refreshed with the rest of the menu.
            #: The click handlers read this instead of shelling out again.
            self._connector: dict[str, Any] = {}
            self.refresh()
            # One DB-backed hub read at startup. NOT wired into the 60 s timer
            # or the file-watcher — those stay DB-free so nothing polls SQLite.
            self.refresh_hub()

        def refresh(self, *_args: object) -> None:
            """Reload state.json and update every menu label.

            Cheap (one file read + dict lookups); safe to call from a
            timer, a file-watcher callback, or after a manual action.
            v2.4.4: hides update notice + impact summary when their
            string is empty (earned silence — no signal, no row).
            """
            try:
                strings = render_menu_strings(read_state())
            except Exception as e:
                logger.debug("bar.refresh: %s", e)
                return
            # Connector status: launchctl + tailscale, not SQLite — so this
            # respects the "never poll the DB" rule. Cached for the click
            # handlers so they don't each re-shell-out.
            self._connector = _read_connector_status()
            try:
                info = self._info
                # Update notice — earned silence when up to date.
                update_line = strings.get("update") or ""
                info["update"].title = update_line or "Update available — get it"
                info["update"].hidden = not update_line

                # Plain-language status headline. "Memee is on" always (the app
                # is running); append connection state when an app is linked.
                connected = bool(self._connector.get("connected"))
                info["header"].title = (
                    "Memee is on · connected" if connected else "Memee is on"
                )
                # The "Connect an AI app…" parent shows a ✓ once connected.
                self._hub_items["connect"].title = (
                    "Connected apps ✓" if connected else "Connect an AI app…"
                )
            except (IndexError, KeyError) as e:
                logger.debug("bar.refresh layout drift: %s", e)

        def on_refresh_click(self, _sender: object) -> None:
            """Header click: re-read status (harmless, non-destructive)."""
            self.refresh()
            self.refresh_hub()

        # ── Action: open PyPI / brew page for an upgrade ─────────
        def on_open_update(self, _sender: object) -> None:
            """Clicking the update notice opens PyPI in the browser so
            the user can read the release notes before upgrading."""
            try:
                if sys.platform == "darwin":
                    subprocess.Popen(["open", "https://pypi.org/project/memee/"])
                elif sys.platform.startswith("linux"):
                    subprocess.Popen(["xdg-open", "https://pypi.org/project/memee/"])
            except OSError:
                pass

        # ── Actions ─────────────────────────────────────────────

        def on_open_state(self, _sender: object) -> None:
            target = _resolve_last_brief_artifact()
            if target is not None:
                _open_in_default_app(target)

        def on_dream(self, _sender: object) -> None:
            _spawn_dream()
            # Immediate refresh so the popover reflects the totals
            # rumble that dream's first phase will eventually trigger.
            self.refresh()

        # ── Memory hub (F3) ─────────────────────────────────────

        def refresh_hub(self, *_args: object) -> None:
            """Repopulate the DB-backed hub sections. Called at startup and
            after a user action — never from the timer/watcher (no DB poll).

            Each section obeys earned silence: an empty helper result hides
            the row/submenu entirely.
            """
            try:
                import functools

                import rumps
            except Exception:  # pragma: no cover - GUI dependent
                return
            session = _hub_session()
            if session is None:
                return
            try:
                items = self._hub_items

                # The realm counts ride on the clickable "Memory" parent title
                # (e.g. "Memory · 4 pro · 1 personal · 0 project") instead of a
                # grey child row — so the headline number shows without adding
                # a non-clickable line.
                # "What Memee remembers" ▸ — one flat, readable submenu. Each
                # profile fact is CLICKABLE and clicking it forgets it (so no
                # item is inert). Recent activity is shown under a clear
                # "Recent (view only)" label. Empty → a single plain hint, so
                # a new user always sees what the item is for.
                rem = items["remembers"]
                rem.clear()
                from memee.engine.profile import get_profile

                try:
                    facts = get_profile(session)
                except Exception:
                    facts = []
                elines = hub_recent_episodes(session)

                if not facts and not elines:
                    hint = rumps.MenuItem("Nothing yet — use “Tell Memee about you…”")
                    hint.set_callback(None)
                    rem.add(hint)
                else:
                    if facts:
                        for fact in facts:
                            label = f"{fact.topic}: {fact.content}"
                            if len(label) > 48:
                                label = label[:47] + "…"
                            rem.add(
                                rumps.MenuItem(
                                    label,
                                    callback=functools.partial(
                                        self.on_remove_fact, topic=fact.topic
                                    ),
                                )
                            )
                        forget_hint = rumps.MenuItem("  (click a line above to forget it)")
                        forget_hint.set_callback(None)
                        rem.add(forget_hint)
                    if elines:
                        rem.add(rumps.separator)
                        header = rumps.MenuItem("Recent (view only)")
                        header.set_callback(None)
                        rem.add(header)
                        for ln in elines:
                            it = rumps.MenuItem(ln)
                            it.set_callback(None)
                            rem.add(it)

                # Sharing toggle — plain label with a ✓/✗, greyed when org
                # policy forbids the personal realm.
                snap = hub_sharing_snapshot(session)
                sh = items["sharing"]
                if not snap.get("personal_allowed"):
                    sh.title = "Share personal memory: off (org policy)"
                    sh.set_callback(None)
                else:
                    on = bool(snap.get("sharing_on"))
                    sh.title = (
                        "Share personal memory with apps  ✓" if on
                        else "Share personal memory with apps"
                    )
                    sh.set_callback(self.on_toggle_sharing)
            except Exception as e:  # pragma: no cover - GUI dependent
                logger.debug("bar.refresh_hub: %s", e)
            finally:
                try:
                    session.close()
                except Exception:  # pragma: no cover - defensive
                    pass

        def on_toggle_sharing(self, _sender: object) -> None:
            """Flip ``sharing.personal`` on the brain policy (never in Pro-off)."""
            session = _hub_session()
            if session is None:
                return
            try:
                snap = hub_sharing_snapshot(session)
                if not snap.get("personal_allowed"):
                    _notify(
                        "Personal sharing disabled",
                        "Your org policy keeps personal memory off.",
                    )
                    return
                new_state = hub_set_personal_sharing(session, not snap["sharing_on"])
                _notify(
                    "Personal memory sharing",
                    "ON — agents now see it" if new_state else "OFF — kept private",
                )
            finally:
                try:
                    session.close()
                except Exception:  # pragma: no cover - defensive
                    pass
            self.refresh_hub()

        def on_edit_profile(self, _sender: object) -> None:
            """Prompt for a fact ("topic = content") and pin it to the profile."""
            try:
                import rumps

                response = rumps.Window(
                    title="Edit profile",
                    message="Add a fact:  topic = content  (or  topic: content)",
                    default_text="",
                    ok="Save",
                    cancel="Cancel",
                    dimensions=(360, 100),
                ).run()
            except Exception as e:  # pragma: no cover - GUI dependent
                logger.debug("bar.edit_profile window: %s", e)
                return
            if not getattr(response, "clicked", False):
                return
            parsed = parse_profile_input(getattr(response, "text", ""))
            if parsed is None:
                _notify("Profile unchanged", "Use  topic = content")
                return
            topic, content = parsed
            session = _hub_session()
            if session is None:
                return
            try:
                from memee.engine.profile import set_fact

                set_fact(session, topic, content, pinned=True, source="menubar")
                _notify("Profile updated", topic)
            except ValueError as e:
                # Hard-blocked content (IDs / credentials) or empty field.
                _notify("Not saved", str(e))
            except Exception as e:  # pragma: no cover - defensive
                logger.debug("bar.edit_profile set_fact: %s", e)
            finally:
                try:
                    session.close()
                except Exception:  # pragma: no cover - defensive
                    pass
            self.refresh_hub()

        def on_remove_fact(self, _sender: object, topic: str = "") -> None:
            """Forget one profile fact by topic (from the Forget submenu)."""
            if not topic:
                return
            session = _hub_session()
            if session is None:
                return
            try:
                from memee.engine.profile import remove_fact

                if remove_fact(session, topic):
                    _notify("Forgotten", topic)
            except Exception as e:  # pragma: no cover - defensive
                logger.debug("bar.remove_fact: %s", e)
            finally:
                try:
                    session.close()
                except Exception:  # pragma: no cover - defensive
                    pass
            self.refresh_hub()

        # ── Connector actions (v2.4.19) ─────────────────────────

        def on_copy_connector_url(self, _sender: object) -> None:
            """Click the connector line → copy its paste URL to the clipboard."""
            url = (self._connector or {}).get("url") or ""
            if url and _copy_to_clipboard(url):
                _notify("Connector URL copied", url)
            else:
                _notify(
                    "No connector yet",
                    "Run `memee connector up` to create one.",
                )

        def on_copy_owner_code(self, _sender: object) -> None:
            """Copy the owner code so the user can paste it into the app's
            approval screen. Read through the connector module (which reads
            it through oauth) — never generated here."""
            try:
                from memee.connector import connector_code
                code = connector_code()
            except Exception:
                code = ""
            if code and _copy_to_clipboard(code):
                _notify("Owner code copied", "Paste it in the app to approve.")
            else:
                _notify("Owner code unavailable", "Try `memee connector code`.")

        def on_show_qr(self, _sender: object) -> None:
            """Show a scannable QR of the connector URL (or the URL as text)."""
            url = (self._connector or {}).get("url") or ""
            if not url:
                _notify("No connector yet", "Run `memee connector up` first.")
                return
            try:
                import rumps

                rumps.alert(
                    title="Scan to connect",
                    message=render_qr_text(url),
                    ok="Done",
                )
            except Exception as e:  # pragma: no cover - GUI dependent
                logger.debug("bar.qr: %s", e)

        # ── Timer fallback (60 s) ───────────────────────────────

        @rumps.timer(60)
        def _tick(self, _sender: object) -> None:
            self.refresh()

    return MemeeBarApp()


def _hide_from_dock() -> None:
    """Make the menubar app menu-bar-only (no Dock, no Cmd+Tab).

    pipx-installed rumps apps run under a plain Python interpreter, not a
    proper ``.app`` bundle, so macOS shows a generic "Python" Dock icon and
    a Cmd+Tab entry. The reliable runtime fix is the NSApplication
    *activation policy*: ``NSApplicationActivationPolicyAccessory`` (== 1)
    marks the process as a UI element that lives only in the menu bar.

    This replaces the v2.4.9 attempt that mutated ``NSBundle``'s
    ``LSUIElement`` info-dict key. That key is only read from a bundle's
    Info.plist *at launch*, so mutating the running interpreter's dict was
    a no-op for the Dock — and could leave the app registered as a regular
    foreground app. ``setActivationPolicy_`` is the documented, supported
    runtime path and, unlike LSUIElement, must be called *after* the shared
    NSApplication exists (i.e. after ``rumps.App`` is constructed).

    Idempotent. Falls through silently when AppKit isn't available
    (non-macOS, missing pyobjc) so the surrounding code stays portable.
    """
    try:
        from AppKit import NSApplication  # pyobjc — transitive dep of rumps

        # NSApplicationActivationPolicyAccessory == 1: menu-bar/UI-element
        # only — no Dock tile, no Cmd+Tab, no application menu bar. The
        # integer is a stable AppKit ABI value; hard-coded so a missing
        # symbol export can't break the import.
        NSApplication.sharedApplication().setActivationPolicy_(1)
    except Exception:
        pass


def run() -> int:
    """Foreground entry point for ``memee bar start``.

    Returns an exit code so the CLI wrapper can propagate it sensibly.
    rumps' run loop blocks until the user quits via the menu (or a
    SIGTERM from launchctl).
    """
    if sys.platform != "darwin":
        sys.stderr.write(
            "memee bar: macOS-only in v2.3.0 — Linux/Windows support is on "
            "the roadmap, see CHANGELOG. Skipping.\n"
        )
        return 2

    try:
        import rumps  # noqa: F401
    except ImportError:
        sys.stderr.write(
            "memee bar: rumps not installed. Run: "
            "pipx install --force 'memee[bar]'\n"
        )
        return 2

    # File-watcher: refresh on state.json change. watchdog is a soft
    # dependency — fall back to the 60s rumps timer if it's missing so
    # the app still works.
    app = _build_app()

    # Hide the host Python process from the Dock + Cmd+Tab. Must run AFTER
    # rumps.App constructs the shared NSApplication — setActivationPolicy_
    # is a runtime call, not a launch-time Info.plist key (the v2.4.9 bug).
    _hide_from_dock()
    try:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        class _StateChanged(FileSystemEventHandler):
            def __init__(self, target_path: Path) -> None:
                self._target = target_path

            def on_modified(self, event):  # type: ignore[override]
                if Path(str(event.src_path)) == self._target:
                    app.refresh()

        path = Path(str(state_path()))
        path.parent.mkdir(parents=True, exist_ok=True)
        observer = Observer()
        observer.schedule(
            _StateChanged(path), str(path.parent), recursive=False,
        )
        observer.start()
    except ImportError:
        observer = None
        logger.debug("watchdog missing — 60s timer fallback only")

    try:
        app.run()
    finally:
        if observer is not None:
            try:
                observer.stop()
                observer.join(timeout=2.0)
            except Exception:
                pass

    return 0
