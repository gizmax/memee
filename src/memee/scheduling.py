"""Nightly ``memee dream`` scheduling — launchd on macOS, cron on Linux.

The dream engine (propagate → connect → contradictions → promote) and the
FSRS/aging lifecycle both assume they run *regularly*. Until v2.4.19
nothing ever ran them: ``memee doctor`` counted stale hypotheses and
printed "Consider running: memee dream", which is a diagnosis, not a fix.
This module is the fix — one place that installs, removes, and inspects a
recurring job so the engine actually gets its nightly pass.

Platforms
---------

``darwin``
    A per-user LaunchAgent at ``~/Library/LaunchAgents/com.memee.dream.plist``
    with ``StartCalendarInterval`` (03:30 by default) and stdout/stderr
    routed to ``~/.memee/dream.log``. ``ProgramArguments`` uses the
    *absolute* path of the ``memee`` binary — launchd's environment has
    almost no PATH, so a bare ``memee`` would never resolve.

``linux``
    One crontab line carrying the marker comment ``# memee-dream``.
    Install rewrites the user crontab with every marked line dropped and
    exactly one fresh line appended, which is what makes a second install
    a no-op rather than a second nightly run.

``win32`` (and anything else)
    No writer. :func:`install_dream_schedule` returns a hint pointing at
    ``schtasks`` — shelling out to Task Scheduler for a job nobody has
    asked for yet is more surface than it is worth.

Testability
-----------

Every ``launchctl`` / ``crontab`` invocation goes through :func:`_run`,
and the platform is read through :func:`_platform`. Tests monkeypatch
those two and assert on the *text* of the plist and the cron line — no
test ever touches the real scheduler.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from memee.perms import touch_private

LABEL = "com.memee.dream"
PLIST_NAME = f"{LABEL}.plist"

#: Marker comment that identifies our crontab line. Anything carrying it
#: is ours to rewrite or delete; anything else in the crontab is left
#: alone, byte for byte.
CRON_MARKER = "# memee-dream"

DEFAULT_HOUR = 3
DEFAULT_MINUTE = 30


# ── environment probes (monkeypatched in tests) ──


def _platform() -> str:
    """``sys.platform``, isolated so tests can pretend to be another OS."""
    return sys.platform


def _run(args: list[str], input_text: str | None = None) -> tuple[int, str]:
    """Run a scheduler command. The one place this module shells out.

    Returns ``(returncode, combined output)``. A missing binary is not an
    exception — it is a non-zero rc with the reason in the output, so
    callers report "cron not available" rather than crashing a wizard.
    """
    try:
        proc = subprocess.run(
            args,
            check=False,
            capture_output=True,
            text=True,
            input=input_text,
        )
    except (FileNotFoundError, OSError) as exc:  # pragma: no cover - env dependent
        return 127, f"{args[0]} unavailable: {exc}"
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


# ── paths ──


def memee_home() -> Path:
    """``~/.memee``, honouring ``MEMEE_HOME`` like the rest of the codebase."""
    return Path(os.environ.get("MEMEE_HOME") or (Path.home() / ".memee"))


def dream_log_path() -> Path:
    return memee_home() / "dream.log"


def dream_result_path() -> Path:
    return memee_home() / "dream-last.json"


def note_dream_result(errors: list[str]) -> None:
    """Leave the outcome of a finished (or broken) dream for ``memee doctor``."""
    from datetime import datetime

    try:
        path = dream_result_path()
        touch_private(path)
        path.write_text(json.dumps({
            "at": datetime.now().isoformat(timespec="minutes"), "errors": errors,
        }, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def last_dream_result() -> dict[str, Any]:
    try:
        data = json.loads(dream_result_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def launch_agents_dir() -> Path:
    """``~/Library/LaunchAgents`` honouring ``$HOME`` (tests redirect it)."""
    return (
        Path(os.environ.get("HOME") or str(Path.home()))
        / "Library"
        / "LaunchAgents"
    )


def plist_path() -> Path:
    return launch_agents_dir() / PLIST_NAME


def resolve_memee_binary() -> str | None:
    """Absolute path of the ``memee`` executable, or ``None``.

    Order: the binary that launched this process (``sys.argv[0]`` — a
    pipx/venv shim, already absolute in practice), then ``sys.prefix/bin``
    (the venv running the wizard), then ``PATH``. Only an existing,
    executable file counts: a scheduler entry pointing at a name that
    does not resolve is worse than no entry, because it fails silently
    every night.
    """
    argv0 = (sys.argv[0] or "").strip()
    if argv0:
        candidate = Path(argv0)
        if candidate.name.startswith("memee"):
            resolved = candidate if candidate.is_absolute() else candidate.resolve()
            if resolved.is_file() and os.access(resolved, os.X_OK):
                return str(resolved)

    in_prefix = Path(sys.prefix) / "bin" / "memee"
    if in_prefix.is_file() and os.access(in_prefix, os.X_OK):
        return str(in_prefix)

    found = shutil.which("memee")
    return found or None


# ── payload builders (pure text — this is what tests assert on) ──


def build_plist(
    hour: int = DEFAULT_HOUR,
    minute: int = DEFAULT_MINUTE,
    binary: str = "memee",
) -> dict[str, Any]:
    """The LaunchAgent job spec as a plain dict.

    ``RunAtLoad`` is deliberately **False**: dream is a batch pass over
    the whole DB, and firing it at every login would make it a startup
    tax instead of a nightly one. ``StartCalendarInterval`` alone means
    launchd also catches up a missed run when the Mac wakes.
    """
    log = str(dream_log_path())
    return {
        "Label": LABEL,
        "ProgramArguments": [binary, "dream"],
        "StartCalendarInterval": {"Hour": int(hour), "Minute": int(minute)},
        "RunAtLoad": False,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": {
            "PATH": (
                f"{Path(sys.prefix) / 'bin'}:"
                f"/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"
            ),
        },
    }


def build_plist_bytes(
    hour: int = DEFAULT_HOUR,
    minute: int = DEFAULT_MINUTE,
    binary: str = "memee",
) -> bytes:
    return plistlib.dumps(build_plist(hour, minute, binary), sort_keys=False)


def build_cron_line(
    hour: int = DEFAULT_HOUR,
    minute: int = DEFAULT_MINUTE,
    binary: str = "memee",
) -> str:
    """One crontab line, marker last so ``endswith`` identifies it."""
    log = dream_log_path()
    return (
        f"{int(minute)} {int(hour)} * * * {binary} dream "
        f">> {log} 2>&1 {CRON_MARKER}"
    )


def _strip_marked(crontab_text: str) -> list[str]:
    """Every line of ``crontab_text`` that is not ours."""
    return [
        line
        for line in crontab_text.splitlines()
        if not line.strip().endswith(CRON_MARKER)
    ]


def _read_crontab() -> tuple[bool, str]:
    """``(available, text)``. An empty crontab is available with no text."""
    rc, out = _run(["crontab", "-l"])
    if rc == 0:
        return True, out
    # `crontab -l` exits 1 with "no crontab for <user>" when the user has
    # none yet — that is an empty crontab, not a missing cron.
    if "no crontab" in out.lower():
        return True, ""
    return False, out


def _write_crontab(lines: list[str]) -> tuple[int, str]:
    body = "\n".join(line for line in lines if line is not None).strip("\n")
    return _run(["crontab", "-"], input_text=(body + "\n") if body else "\n")


def _launchctl(*args: str) -> tuple[int, str]:
    return _run(["launchctl", *args])


# ── public API ──


def install_dream_schedule(
    hour: int = DEFAULT_HOUR,
    minute: int = DEFAULT_MINUTE,
    binary: str | None = None,
) -> dict[str, Any]:
    """Install (or refresh) the nightly ``memee dream`` job. Idempotent.

    Returns a result dict: ``ok``, ``platform``, ``schedule`` (``HH:MM``),
    ``message``, plus ``path`` (macOS) or ``line`` (Linux). Never raises —
    the setup wizard calls this and a scheduler hiccup must not abort
    onboarding.
    """
    plat = _platform()
    schedule = f"{int(hour):02d}:{int(minute):02d}"
    resolved = binary or resolve_memee_binary()

    if plat == "darwin":
        if not resolved:
            return {
                "ok": False,
                "platform": plat,
                "schedule": schedule,
                "message": (
                    "No `memee` binary found on PATH — launchd needs an "
                    "absolute path. Install with `pipx install memee` and retry."
                ),
            }
        target_dir = launch_agents_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        target = plist_path()
        target.write_bytes(build_plist_bytes(hour, minute, resolved))
        touch_private(dream_log_path())

        uid = os.getuid()
        domain = f"gui/{uid}"
        # Bootout first so a re-install replaces the loaded job instead of
        # racing an older copy of it. A failure here is expected on a
        # first install and deliberately ignored.
        _launchctl("bootout", f"{domain}/{LABEL}")
        rc, msg = _launchctl("bootstrap", domain, str(target))
        if rc != 0:
            rc, msg = _launchctl("load", str(target))
        loaded = rc == 0
        return {
            "ok": True,
            "platform": plat,
            "schedule": schedule,
            "path": str(target),
            "binary": resolved,
            "loaded": loaded,
            "message": (
                f"LaunchAgent installed — `memee dream` runs at {schedule} daily."
                if loaded
                else (
                    f"plist written to {target} but launchctl refused it: {msg}. "
                    f"It will load on next login."
                )
            ),
        }

    if plat.startswith("linux"):
        if not resolved:
            return {
                "ok": False,
                "platform": plat,
                "schedule": schedule,
                "message": (
                    "No `memee` binary found on PATH — cron runs with a "
                    "minimal PATH and needs an absolute path."
                ),
            }
        available, existing = _read_crontab()
        if not available:
            return {
                "ok": False,
                "platform": plat,
                "schedule": schedule,
                "message": f"crontab unavailable: {existing}",
            }
        line = build_cron_line(hour, minute, resolved)
        lines = _strip_marked(existing)
        lines.append(line)
        touch_private(dream_log_path())
        rc, msg = _write_crontab(lines)
        if rc != 0:
            return {
                "ok": False,
                "platform": plat,
                "schedule": schedule,
                "line": line,
                "message": f"could not write crontab: {msg}",
            }
        return {
            "ok": True,
            "platform": plat,
            "schedule": schedule,
            "line": line,
            "binary": resolved,
            "message": f"crontab entry installed — `memee dream` runs at {schedule} daily.",
        }

    return {
        "ok": False,
        "platform": plat,
        "schedule": schedule,
        "message": (
            "Automatic scheduling is macOS/Linux only. On Windows, run:\n"
            f'  schtasks /Create /SC DAILY /ST {schedule} /TN MemeeDream '
            f'/TR "{resolved or "memee"} dream"'
        ),
    }


def uninstall_dream_schedule() -> dict[str, Any]:
    """Remove the nightly job. Idempotent — absent is a success, not an error."""
    plat = _platform()

    if plat == "darwin":
        target = plist_path()
        if not target.exists():
            return {
                "ok": True,
                "platform": plat,
                "removed": False,
                "path": str(target),
                "message": "No dream schedule was installed.",
            }
        _launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
        _launchctl("unload", str(target))
        try:
            target.unlink()
        except OSError as exc:
            return {
                "ok": False,
                "platform": plat,
                "removed": False,
                "path": str(target),
                "message": f"could not delete {target}: {exc}",
            }
        return {
            "ok": True,
            "platform": plat,
            "removed": True,
            "path": str(target),
            "message": "Dream schedule removed.",
        }

    if plat.startswith("linux"):
        available, existing = _read_crontab()
        if not available:
            return {
                "ok": False,
                "platform": plat,
                "removed": False,
                "message": f"crontab unavailable: {existing}",
            }
        kept = _strip_marked(existing)
        if len(kept) == len(existing.splitlines()):
            return {
                "ok": True,
                "platform": plat,
                "removed": False,
                "message": "No dream schedule was installed.",
            }
        rc, msg = _write_crontab(kept)
        if rc != 0:
            return {
                "ok": False,
                "platform": plat,
                "removed": False,
                "message": f"could not write crontab: {msg}",
            }
        return {
            "ok": True,
            "platform": plat,
            "removed": True,
            "message": "Dream schedule removed from crontab.",
        }

    return {
        "ok": True,
        "platform": plat,
        "removed": False,
        "message": "Nothing to remove — scheduling is macOS/Linux only.",
    }


def dream_schedule_status() -> dict[str, Any]:
    """What is scheduled right now. Never raises; every probe is fenced.

    ``installed`` answers "is there a job"; ``loaded`` (macOS) answers
    "did launchd accept it". A plist on disk that launchd never loaded is
    the failure mode this distinction exists to surface.
    """
    plat = _platform()
    info: dict[str, Any] = {
        "platform": plat,
        "installed": False,
        "loaded": False,
        "schedule": "",
        "log": str(dream_log_path()),
        "supported": plat == "darwin" or plat.startswith("linux"),
    }

    try:
        if plat == "darwin":
            target = plist_path()
            info["path"] = str(target)
            if not target.exists():
                return info
            info["installed"] = True
            try:
                spec = plistlib.loads(target.read_bytes())
                cal = spec.get("StartCalendarInterval") or {}
                info["schedule"] = (
                    f"{int(cal.get('Hour', 0)):02d}:{int(cal.get('Minute', 0)):02d}"
                )
                args = spec.get("ProgramArguments") or []
                info["binary"] = args[0] if args else ""
            except Exception:
                info["schedule"] = "?"
            rc, _out = _launchctl("print", f"gui/{os.getuid()}/{LABEL}")
            info["loaded"] = rc == 0
            return info

        if plat.startswith("linux"):
            available, existing = _read_crontab()
            if not available:
                info["error"] = existing
                return info
            marked = [
                line
                for line in existing.splitlines()
                if line.strip().endswith(CRON_MARKER)
            ]
            if not marked:
                return info
            info["installed"] = True
            info["loaded"] = True  # cron has no separate load step
            info["line"] = marked[0]
            info["entries"] = len(marked)
            fields = marked[0].split()
            if len(fields) >= 2:
                try:
                    info["schedule"] = f"{int(fields[1]):02d}:{int(fields[0]):02d}"
                except ValueError:
                    info["schedule"] = "?"
            return info
    except Exception as exc:  # pragma: no cover - defensive
        info["error"] = str(exc)

    return info


# ── Interval jobs (Inbox sources) ────────────────────────────────────────
#
# ``memee sync claude-ai`` wants to run *every hour*, not at a calendar
# time, and it is not the only recurring job Memee will ever grow. The
# helpers below generalise the dream installer for interval jobs without
# touching it: a job is a (label, argv, cron marker, log file) tuple;
# launchd gets ``StartInterval`` seconds, cron gets ``0 */N * * *``. They go
# through the same ``_platform`` / ``_run`` seams, so a test's
# ``FakeScheduler`` covers them unchanged.

SYNC_LABEL = "com.memee.sync-claude-ai"
SYNC_CRON_MARKER = "# memee-sync-claude-ai"
SYNC_LOG_NAME = "sync-claude-ai.log"
SYNC_ARGS = ["sync", "claude-ai"]
DEFAULT_SYNC_EVERY_HOURS = 1


def job_plist_path(label: str) -> Path:
    return launch_agents_dir() / f"{label}.plist"


def build_interval_plist(
    label: str,
    args: list[str],
    every_seconds: int,
    log: Path,
    binary: str = "memee",
) -> dict[str, Any]:
    """LaunchAgent spec for a job that repeats every ``every_seconds``.

    ``RunAtLoad`` is True here (unlike dream): an interval job's first
    tick is otherwise a full interval after login, and a sync that starts
    an hour late for no reason reads as broken.
    """
    return {
        "Label": label,
        "ProgramArguments": [binary, *args],
        "StartInterval": int(every_seconds),
        "RunAtLoad": True,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "EnvironmentVariables": {
            "PATH": (
                f"{Path(sys.prefix) / 'bin'}:"
                f"/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"
            ),
        },
    }


def build_interval_cron_line(
    args: list[str],
    every_hours: int,
    log: Path,
    marker: str,
    binary: str = "memee",
) -> str:
    every_hours = max(1, int(every_hours))
    hour_field = "*" if every_hours == 1 else f"*/{every_hours}"
    return f"0 {hour_field} * * * {binary} {' '.join(args)} >> {log} 2>&1 {marker}"


def _strip_marker(crontab_text: str, marker: str) -> list[str]:
    return [
        line for line in crontab_text.splitlines()
        if not line.strip().endswith(marker)
    ]


def install_interval_job(
    label: str,
    args: list[str],
    *,
    every_hours: int,
    log: Path,
    cron_marker: str,
    binary: str | None = None,
) -> dict[str, Any]:
    """Install (or refresh) a recurring job. Idempotent; never raises."""
    plat = _platform()
    every_hours = max(1, int(every_hours))
    schedule = f"every {every_hours}h"
    resolved = binary or resolve_memee_binary()
    what = f"`memee {' '.join(args)}`"

    if plat == "darwin":
        if not resolved:
            return {"ok": False, "platform": plat, "schedule": schedule,
                    "message": "No `memee` binary found on PATH — launchd needs "
                               "an absolute path."}
        target = job_plist_path(label)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(plistlib.dumps(
            build_interval_plist(label, args, every_hours * 3600, log, resolved),
            sort_keys=False,
        ))
        touch_private(log)
        domain = f"gui/{os.getuid()}"
        _launchctl("bootout", f"{domain}/{label}")
        rc, msg = _launchctl("bootstrap", domain, str(target))
        if rc != 0:
            rc, msg = _launchctl("load", str(target))
        loaded = rc == 0
        return {
            "ok": True, "platform": plat, "schedule": schedule, "path": str(target),
            "binary": resolved, "loaded": loaded,
            "message": (
                f"LaunchAgent installed — {what} runs {schedule}."
                if loaded else
                f"plist written to {target} but launchctl refused it: {msg}. "
                "It will load on next login."
            ),
        }

    if plat.startswith("linux"):
        if not resolved:
            return {"ok": False, "platform": plat, "schedule": schedule,
                    "message": "No `memee` binary found on PATH — cron needs "
                               "an absolute path."}
        available, existing = _read_crontab()
        if not available:
            return {"ok": False, "platform": plat, "schedule": schedule,
                    "message": f"crontab unavailable: {existing}"}
        line = build_interval_cron_line(args, every_hours, log, cron_marker, resolved)
        lines = _strip_marker(existing, cron_marker)
        lines.append(line)
        touch_private(log)
        rc, msg = _write_crontab(lines)
        if rc != 0:
            return {"ok": False, "platform": plat, "schedule": schedule, "line": line,
                    "message": f"could not write crontab: {msg}"}
        return {"ok": True, "platform": plat, "schedule": schedule, "line": line,
                "binary": resolved,
                "message": f"crontab entry installed — {what} runs {schedule}."}

    return {
        "ok": False, "platform": plat, "schedule": schedule,
        "message": (
            "Automatic scheduling is macOS/Linux only. On Windows, run:\n"
            f'  schtasks /Create /SC HOURLY /MO {every_hours} /TN Memee-{label} '
            f'/TR "{resolved or "memee"} {" ".join(args)}"'
        ),
    }


def uninstall_interval_job(label: str, *, cron_marker: str) -> dict[str, Any]:
    """Remove a recurring job. Idempotent — absent is a success."""
    plat = _platform()
    if plat == "darwin":
        target = job_plist_path(label)
        if not target.exists():
            return {"ok": True, "platform": plat, "removed": False, "path": str(target),
                    "message": "No schedule was installed."}
        _launchctl("bootout", f"gui/{os.getuid()}/{label}")
        _launchctl("unload", str(target))
        try:
            target.unlink()
        except OSError as exc:
            return {"ok": False, "platform": plat, "removed": False, "path": str(target),
                    "message": f"could not delete {target}: {exc}"}
        return {"ok": True, "platform": plat, "removed": True, "path": str(target),
                "message": "Schedule removed."}

    if plat.startswith("linux"):
        available, existing = _read_crontab()
        if not available:
            return {"ok": False, "platform": plat, "removed": False,
                    "message": f"crontab unavailable: {existing}"}
        kept = _strip_marker(existing, cron_marker)
        if len(kept) == len(existing.splitlines()):
            return {"ok": True, "platform": plat, "removed": False,
                    "message": "No schedule was installed."}
        rc, msg = _write_crontab(kept)
        if rc != 0:
            return {"ok": False, "platform": plat, "removed": False,
                    "message": f"could not write crontab: {msg}"}
        return {"ok": True, "platform": plat, "removed": True,
                "message": "Schedule removed from crontab."}

    return {"ok": True, "platform": plat, "removed": False,
            "message": "Nothing to remove — scheduling is macOS/Linux only."}


def interval_job_status(label: str, *, cron_marker: str, log: Path) -> dict[str, Any]:
    """Is the job installed (and, on macOS, loaded)? Never raises."""
    plat = _platform()
    info: dict[str, Any] = {
        "platform": plat, "installed": False, "loaded": False, "schedule": "",
        "log": str(log), "supported": plat == "darwin" or plat.startswith("linux"),
    }
    try:
        if plat == "darwin":
            target = job_plist_path(label)
            info["path"] = str(target)
            if not target.exists():
                return info
            info["installed"] = True
            try:
                spec = plistlib.loads(target.read_bytes())
                secs = int(spec.get("StartInterval") or 0)
                info["schedule"] = (
                    f"every {secs // 3600}h" if secs >= 3600 else f"every {secs}s"
                )
                args = spec.get("ProgramArguments") or []
                info["binary"] = args[0] if args else ""
            except Exception:
                info["schedule"] = "?"
            rc, _out = _launchctl("print", f"gui/{os.getuid()}/{label}")
            info["loaded"] = rc == 0
            return info
        if plat.startswith("linux"):
            available, existing = _read_crontab()
            if not available:
                info["error"] = existing
                return info
            marked = [
                ln for ln in existing.splitlines() if ln.strip().endswith(cron_marker)
            ]
            if not marked:
                return info
            info["installed"] = True
            info["loaded"] = True
            info["line"] = marked[0]
            fields = marked[0].split()
            if len(fields) >= 2:
                hour = fields[1]
                info["schedule"] = (
                    "every 1h" if hour == "*" else f"every {hour.lstrip('*/')}h"
                )
            return info
    except Exception as exc:  # pragma: no cover - defensive
        info["error"] = str(exc)
    return info


# ── the sync job, concretely ──


def sync_log_path() -> Path:
    return memee_home() / SYNC_LOG_NAME


def install_sync_schedule(every_hours: int = DEFAULT_SYNC_EVERY_HOURS) -> dict[str, Any]:
    """Install the hourly ``memee sync claude-ai`` job."""
    return install_interval_job(
        SYNC_LABEL, SYNC_ARGS, every_hours=every_hours,
        log=sync_log_path(), cron_marker=SYNC_CRON_MARKER,
    )


def uninstall_sync_schedule() -> dict[str, Any]:
    return uninstall_interval_job(SYNC_LABEL, cron_marker=SYNC_CRON_MARKER)


def sync_schedule_status() -> dict[str, Any]:
    return interval_job_status(
        SYNC_LABEL, cron_marker=SYNC_CRON_MARKER, log=sync_log_path()
    )
