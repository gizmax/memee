"""One-command remote connector for the Claude / ChatGPT mobile apps.

The problem this closes: putting Memee in front of the Claude app on a
phone used to be a ten-step ritual — start ``memee serve`` by hand, hand-
write a LaunchAgent plist so it survives a reboot, work out the tailnet
hostname, set three environment variables, run ``tailscale funnel``, and
finally read the owner code out of a 0600 file with ``cat``. Every step
was a place to get it wrong, and the audit caught a user typing the plist
by hand.

``memee connector up`` does all of it:

* finds the ``tailscale`` binary (the app bundle *and* ``$PATH``),
* writes and loads a LaunchAgent — ``com.memee.serve`` — that runs
  ``memee serve --transport http --host 127.0.0.1 --port 7877`` with
  ``MEMEE_PUBLIC_URL`` and ``MEMEE_ALLOWED_HOSTS`` already filled in from
  the tailnet name, so OAuth turns on and the endpoint is reachable,
* opens the Funnel with ``tailscale funnel --bg <port>``,
* prints the one URL to paste into the app, the owner code to approve
  with, and the three taps that finish the job in the Claude app.

Design mirrors :mod:`memee.scheduling`: everything that shells out goes
through the thin :func:`_run` (and the platform through :func:`_platform`
/ binary discovery through :func:`find_tailscale`), so tests monkeypatch
those and assert on the *text* of the plist, the URL, and the printed
steps — no test ever loads a LaunchAgent or opens a real Funnel.

The connector deliberately reuses, never re-implements:

* the LaunchAgent plist machinery pattern from :mod:`memee.scheduling`,
* the owner code from :func:`memee.oauth.ensure_owner_code` — the same
  secret the consent page checks, read (not re-invented) from
  ``~/.memee/oauth-owner-code``,
* the public-URL / allowed-hosts semantics from :mod:`memee.serve_http`.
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

LABEL = "com.memee.serve"
PLIST_NAME = f"{LABEL}.plist"

DEFAULT_PORT = 7877

#: Minimum seconds launchd waits between respawns of this job. Without it,
#: a job that dies immediately (e.g. its port is already held by another
#: process) respawns on launchd's own default cadence — observed in the
#: field as ~165,000 restarts over three weeks, one every ~10s, each one
#: reprinting the OAuth owner code into connector.log. This bounds the
#: *rate* of that loop; it does not stop it outright (see the module
#: docstring's note on why KeepAlive.SuccessfulExit is not used for that).
THROTTLE_INTERVAL_SECONDS = 60

#: Cap for connector.log before it gets rotated (truncated in place — see
#: `rotate_log_if_needed`). 10 MB default; env-tunable for anyone who wants
#: more history.
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_MAX_BYTES_ENV = "MEMEE_CONNECTOR_LOG_MAX_BYTES"

#: Where a Tailscale.app install keeps its CLI on macOS. The GUI app does
#: not add itself to ``$PATH``, so the app bundle is probed before ``which``.
_TAILSCALE_APP_PATHS = (
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    "/Applications/Tailscale.app/Contents/MacOS/tailscale",
)


#: Seconds before a probe gives up. With Tailscale installed but stopped,
#: ``tailscale funnel status`` never returns.
RUN_TIMEOUT = 10.0
#: Opening or closing a Funnel may wait for the tailnet, so it gets longer.
FUNNEL_TIMEOUT = 90.0


# ── environment probes (monkeypatched in tests) ──


def _platform() -> str:
    """``sys.platform``, isolated so tests can pretend to be another OS."""
    return sys.platform


def _run(args: list[str], input_text: str | None = None) -> tuple[int, str]:
    """Run a command. The one place this module shells out.

    Returns ``(returncode, combined output)``. A missing binary is a
    non-zero rc with the reason in the output, never an exception — the
    same contract as :func:`memee.scheduling._run`, so a Tailscale hiccup
    reports "tailscale unavailable" instead of crashing the CLI. A command
    that does not answer in time is rc 124, so no caller can hang on it.
    """
    opens_funnel = "funnel" in args and "status" not in args
    timeout = FUNNEL_TIMEOUT if opens_funnel else RUN_TIMEOUT
    try:
        proc = subprocess.run(
            args,
            check=False,
            capture_output=True,
            text=True,
            input=input_text,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, f"{Path(args[0]).name} did not answer within {timeout:g} s"
    except (FileNotFoundError, OSError) as exc:  # pragma: no cover - env dependent
        return 127, f"{args[0]} unavailable: {exc}"
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def find_tailscale() -> str | None:
    """Absolute path of the ``tailscale`` CLI, or ``None`` if not installed.

    Order: the macOS app bundle (the GUI install, which never touches
    ``$PATH``), then ``$PATH`` (Homebrew, the Linux package). Only an
    existing, executable file counts.
    """
    for candidate in _TAILSCALE_APP_PATHS:
        p = Path(candidate)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return shutil.which("tailscale")


# ── paths ──


def memee_home() -> Path:
    """``~/.memee``, honouring ``MEMEE_HOME`` like the rest of the codebase."""
    return Path(os.environ.get("MEMEE_HOME") or (Path.home() / ".memee"))


def serve_log_path() -> Path:
    return memee_home() / "connector.log"


def _log_max_bytes() -> int:
    try:
        return max(1024, int(os.environ.get(LOG_MAX_BYTES_ENV, LOG_MAX_BYTES)))
    except ValueError:
        return LOG_MAX_BYTES


def ensure_log_permissions() -> None:
    """Create ``connector.log`` 0600 if it doesn't exist yet; tighten it if
    it does.

    Matters because launchd's ``StandardOutPath``/``StandardErrorPath``
    *create* the file with the process's default umask (0644 in the field)
    the first time it opens it — and that file carries the OAuth owner code
    every time OAuth is on and stdout isn't a TTY (see serve_http's startup
    banner). Pre-creating it 0600 here means launchd's later open() just
    opens the existing file without touching its mode; ``O_CREAT`` only
    sets permissions when it actually creates the file.
    """
    path = serve_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600)
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - defensive
        pass


def rotate_log_if_needed(max_bytes: int | None = None) -> bool:
    """Cap ``connector.log`` at ``max_bytes`` (env ``MEMEE_CONNECTOR_LOG_MAX_BYTES``,
    default 10 MB). Returns whether it rotated anything.

    Truncates the existing file in place rather than renaming it. The log
    is launchd's ``O_APPEND`` redirect target for a long-lived process — an
    already-open append fd writes to the *inode* it holds, not the path, so
    renaming the file out from under a running server would leave it
    writing into an orphaned file forever. Truncating the inode is safe:
    ``O_APPEND`` always seeks to the file's current end before each write,
    so a file truncated to a short tail keeps growing correctly from its
    new, smaller end — which is exactly why this is called from
    `serve_http`'s own startup path, not just from `connector up`.

    Keeps roughly the newest half of the cap (not wiped outright) so a
    crash right before rotation is still diagnosable.
    """
    cap = max_bytes if max_bytes is not None else _log_max_bytes()
    path = serve_log_path()
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    if size <= cap:
        return False

    keep = max(0, cap // 2)
    try:
        with open(path, "rb") as f:
            if keep:
                f.seek(-keep, os.SEEK_END)
            tail = f.read()
        with open(path, "wb") as f:
            f.write(
                f"[memee] connector.log rotated (was over "
                f"{cap // (1024 * 1024)} MB)\n".encode()
            )
            f.write(tail)
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - defensive, e.g. permissions
        return False
    return True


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

    launchd's environment has almost no ``PATH``, so a bare ``memee`` in
    ``ProgramArguments`` would never resolve — the entry has to be
    absolute. Same discovery chain as :func:`memee.scheduling.resolve_memee_binary`.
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

    return shutil.which("memee")


# ── tailnet name discovery ──


def tailscale_hostname(ts_bin: str) -> str:
    """The tailnet DNS name of this machine, or ``""`` if it can't be read.

    ``tailscale status --json`` carries ``Self.DNSName`` (e.g.
    ``myhost.example.ts.net.``) — the authoritative name a Funnel is
    served under. The trailing dot is stripped. Falls back to parsing
    ``tailscale dns status`` when the JSON path is unavailable (older CLI,
    a machine mid-login), and returns ``""`` when neither answers so the
    caller can tell the user Tailscale is not up yet.
    """
    rc, out = _run([ts_bin, "status", "--json"])
    if rc == 0 and out:
        try:
            data = json.loads(out)
            dns = (data.get("Self") or {}).get("DNSName") or ""
            dns = dns.strip().rstrip(".")
            if dns:
                return dns
        except (ValueError, AttributeError):
            pass

    # Fallback: `tailscale dns status` prints lines that include the
    # machine's ``*.ts.net`` name somewhere in free text.
    rc, out = _run([ts_bin, "dns", "status"])
    if rc == 0 and out:
        for token in out.replace(",", " ").split():
            token = token.strip().rstrip(".")
            if token.endswith(".ts.net"):
                return token
    return ""


# ── payload builders (pure text — this is what tests assert on) ──


def public_url_for(hostname: str) -> str:
    """The OAuth issuer URL for a tailnet hostname (``https://<host>``)."""
    host = (hostname or "").strip().rstrip("/.")
    if not host:
        return ""
    if host.startswith("http://") or host.startswith("https://"):
        return host.rstrip("/")
    return f"https://{host}"


def connector_url(public_url: str) -> str:
    """The URL a user pastes into the Claude / ChatGPT connector settings."""
    base = (public_url or "").rstrip("/")
    return f"{base}/mcp" if base else ""


def build_plist(
    *,
    binary: str = "memee",
    port: int = DEFAULT_PORT,
    public_url: str = "",
    allowed_hosts: str = "",
) -> dict[str, Any]:
    """The LaunchAgent job spec as a plain dict.

    ``RunAtLoad`` **and** ``KeepAlive`` are both True (plain booleans, not
    the ``{"SuccessfulExit": ...}`` dict form): unlike the nightly dream
    pass, the connector is a long-lived server that never exits on its own
    — it must come up at login and be restarted if it dies, or the phone
    silently loses its memory. ``KeepAlive.SuccessfulExit`` was considered
    for the 2026-09 duplicate-LaunchAgent incident (two jobs binding the
    same port, one crash-looping every ~10s for weeks) and rejected:
    ``SuccessfulExit: false`` restarts only on a *non-zero* exit, which is
    exactly what a bind failure produces every time — no different from
    plain ``KeepAlive: true``. ``SuccessfulExit: true`` would restart only
    after a *clean* exit, which means the very first crash (a transient
    network blip, a full disk) leaves the connector down until a human
    notices — worse than the loop it would replace, for a service whose
    entire point is to always be reachable. ``ThrottleInterval`` is the
    right tool: it bounds the respawn *rate* without ever giving up, and
    the real fix for the duplicate-agent case is not letting two agents
    exist in the first place (`connector up`'s ``--adopt`` / `connector
    status`'s duplicate warning, both below).

    ``MEMEE_PUBLIC_URL`` switches OAuth on inside the served
    process; ``MEMEE_ALLOWED_HOSTS`` lets the Funnel's Host header through
    the MCP library's DNS-rebinding guard. The owner code is *not* put in
    the environment — the served process reads it from
    ``~/.memee/oauth-owner-code`` via :func:`memee.oauth.ensure_owner_code`,
    the single source of that secret.
    """
    log = str(serve_log_path())
    env: dict[str, str] = {
        "PATH": (
            f"{Path(sys.prefix) / 'bin'}:"
            f"/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"
        ),
    }
    if public_url:
        env["MEMEE_PUBLIC_URL"] = public_url
    if allowed_hosts:
        env["MEMEE_ALLOWED_HOSTS"] = allowed_hosts
    # Carry MEMEE_HOME through only when it is set explicitly — the real
    # product relies on launchd's HOME, but an isolated test/dev home must
    # survive into the served process.
    home_override = os.environ.get("MEMEE_HOME")
    if home_override:
        env["MEMEE_HOME"] = home_override

    return {
        "Label": LABEL,
        "ProgramArguments": [
            binary, "serve",
            "--transport", "http",
            "--host", "127.0.0.1",
            "--port", str(int(port)),
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": THROTTLE_INTERVAL_SECONDS,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": env,
    }


def build_plist_bytes(
    *,
    binary: str = "memee",
    port: int = DEFAULT_PORT,
    public_url: str = "",
    allowed_hosts: str = "",
) -> bytes:
    return plistlib.dumps(
        build_plist(
            binary=binary, port=port,
            public_url=public_url, allowed_hosts=allowed_hosts,
        ),
        sort_keys=False,
    )


def _launchctl(*args: str) -> tuple[int, str]:
    return _run(["launchctl", *args])


# ── duplicate-LaunchAgent detection ──
#
# The 2026-09 incident: `connector up` created ``com.memee.serve``, and a
# hand-made ``com.tom.memee-serve`` was already running the exact same
# ``memee serve --transport http --port 7877`` — nobody told the second one
# to stop when the first was set up. It crash-looped ("address already in
# use") for weeks, printing the OAuth owner code into a 0644 log on every
# restart. This is the actual fix: notice the duplicate before it happens.


def _plist_serve_port(spec: dict) -> int | None:
    """If ``spec`` (a parsed LaunchAgent plist) runs
    ``memee serve --transport http``, the port it binds — the explicit
    ``--port`` value, or :data:`DEFAULT_PORT` when omitted. ``None`` when
    this plist isn't a ``memee serve --transport http`` job at all.
    """
    args = [str(a) for a in (spec.get("ProgramArguments") or [])]
    if "serve" not in args:
        return None
    if "--transport" not in args:
        return None
    i = args.index("--transport")
    if i + 1 >= len(args) or args[i + 1] != "http":
        return None
    if "--port" in args:
        i = args.index("--port")
        try:
            return int(args[i + 1])
        except (IndexError, ValueError):
            return None
    return DEFAULT_PORT


def find_other_serve_agents(port: int = DEFAULT_PORT) -> list[dict[str, str]]:
    """Other LaunchAgents (not :data:`LABEL`) that run
    ``memee serve --transport http`` on ``port``.

    Reads every ``*.plist`` in :func:`launch_agents_dir`; a plist that
    can't be parsed is skipped, not an error — a stray non-LaunchAgent
    file in that directory must never break ``connector up``/``status``.
    Returns ``[{"label": ..., "path": ...}, ...]``, oldest-glob-order.
    """
    found: list[dict[str, str]] = []
    directory = launch_agents_dir()
    if not directory.is_dir():
        return found
    for p in sorted(directory.glob("*.plist")):
        if p.name == PLIST_NAME:
            continue
        try:
            spec = plistlib.loads(p.read_bytes())
        except Exception:
            continue
        if _plist_serve_port(spec) != port:
            continue
        found.append({"label": str(spec.get("Label") or p.stem), "path": str(p)})
    return found


def _adopt_duplicate_agents(agents: list[dict[str, str]]) -> list[str]:
    """Unload (``launchctl bootout``) every duplicate agent found.

    Deliberately does not delete the plist files — that is a more
    destructive action than this tool should take without being asked
    twice, and a stopped-but-still-on-disk LaunchAgent is easy for the
    owner to remove by hand once they've confirmed it's the right one.
    Returns the labels it booted out.
    """
    uid = os.getuid()
    booted: list[str] = []
    for agent in agents:
        _launchctl("bootout", f"gui/{uid}/{agent['label']}")
        booted.append(agent["label"])
    return booted


# ── owner code (read/rotate — never re-invented) ──


def _owner_code_path() -> Path:
    from memee import oauth

    return oauth.owner_code_path()


def connector_code(*, rotate: bool = False) -> str:
    """Return the owner code, or a freshly rotated one when ``rotate=True``.

    Reading is delegated straight to :func:`memee.oauth.ensure_owner_code`
    — this module never generates its own secret, so the code the user
    reads here is byte-for-byte the one the consent page checks. Rotation
    deletes the file and lets ``ensure_owner_code`` mint a new 0600 one;
    live grants keep working (they hold tokens, not the code), but every
    *future* authorization needs the new code.
    """
    from memee import oauth

    if rotate:
        target = _owner_code_path()
        if os.environ.get(oauth.OWNER_CODE_ENV):
            # An env-pinned code cannot be rotated from disk — say so
            # rather than silently returning the pinned value.
            raise RuntimeError(
                f"{oauth.OWNER_CODE_ENV} is set in the environment; unset it "
                "to rotate the on-disk owner code."
            )
        try:
            target.unlink()
        except FileNotFoundError:
            pass
    return oauth.ensure_owner_code()


# ── steps text (shared by `up` and `status`) ──


def app_steps(url: str) -> list[str]:
    """The tap-by-tap the user follows in the Claude app, as plain lines."""
    return [
        "In the Claude app (phone or desktop):",
        "  1. Settings → Connectors → Add custom connector",
        f"  2. Paste this URL:  {url}",
        "  3. Tap Connect, then approve with the owner code below.",
    ]


# ── public API ──


def _preflight(port: int) -> tuple[str | None, dict[str, Any] | None]:
    """Shared front-half of every command: platform + tailscale binary.

    Returns ``(ts_bin, error_result)`` — exactly one is non-None. The
    error dict is a ready-to-return result explaining what to install.
    """
    plat = _platform()
    if plat != "darwin":
        return None, {
            "ok": False,
            "platform": plat,
            "message": (
                "memee connector is macOS-only for now (it drives a macOS "
                "LaunchAgent + Tailscale Funnel). On Linux, run `memee serve "
                "--transport http --public-url https://<your-host>.ts.net` "
                "under your own service manager and open the Funnel manually."
            ),
        }
    ts_bin = find_tailscale()
    if not ts_bin:
        return None, {
            "ok": False,
            "platform": plat,
            "tailscale": False,
            "message": (
                "Tailscale not found. Install it:\n"
                "  brew install --cask tailscale\n"
                "then sign in (the menu-bar app), and re-run `memee connector up`.\n"
                "Tailscale is what gives your Mac a stable https://<name>.ts.net "
                "address the Claude app can reach."
            ),
        }
    return ts_bin, None


def connector_up(port: int = DEFAULT_PORT, *, adopt: bool = False) -> dict[str, Any]:
    """Bring the remote connector up end to end. Idempotent.

    Writes + loads the ``com.memee.serve`` LaunchAgent, opens the Funnel,
    and returns everything the CLI needs to print: ``url`` (paste target),
    ``owner_code``, ``steps`` (the in-app taps), plus ``path`` /
    ``loaded`` / ``funnel`` for diagnostics. Never raises — a wizard calls
    this and a Tailscale hiccup must not abort it.

    Refuses to proceed when another LaunchAgent is already running
    ``memee serve --transport http`` on the same port (the 2026-09
    duplicate-agent incident) unless ``adopt=True``, in which case that
    agent is unloaded (``launchctl bootout`` — the plist file is left on
    disk, see :func:`_adopt_duplicate_agents`) before this one is set up.
    """
    ts_bin, err = _preflight(port)
    if err is not None:
        return err

    binary = resolve_memee_binary()
    if not binary:
        return {
            "ok": False,
            "platform": "darwin",
            "message": (
                "No `memee` binary found on PATH — launchd needs an absolute "
                "path. Install with `pipx install memee` and retry."
            ),
        }

    duplicates = find_other_serve_agents(port)
    adopted: list[str] = []
    if duplicates and not adopt:
        labels = ", ".join(d["label"] for d in duplicates)
        return {
            "ok": False,
            "platform": "darwin",
            "duplicate_agents": duplicates,
            "message": (
                f"Another LaunchAgent is already serving port {port}: "
                f"{labels}. Running a second one is how a connector "
                "crash-loops (two servers fighting over one port).\n"
                "  memee connector up --adopt   # stop it, then set up "
                "com.memee.serve\n"
                "Or remove it yourself: launchctl bootout "
                f"gui/{os.getuid()}/<label> && rm ~/Library/LaunchAgents/"
                "<label>.plist"
            ),
        }
    if duplicates and adopt:
        adopted = _adopt_duplicate_agents(duplicates)

    hostname = tailscale_hostname(ts_bin)
    if not hostname:
        return {
            "ok": False,
            "platform": "darwin",
            "tailscale": True,
            "message": (
                "Tailscale is installed but this machine has no tailnet name "
                "yet. Open the Tailscale menu-bar app and sign in, then re-run "
                "`memee connector up`."
            ),
        }

    public_url = public_url_for(hostname)
    allowed = _host_of(public_url)
    url = connector_url(public_url)

    # Make sure the owner code file exists *before* we print it, and read
    # it through the one function that owns that secret.
    owner_code = connector_code()

    # Write + (re)load the LaunchAgent.
    target_dir = launch_agents_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    target = plist_path()
    target.write_bytes(
        build_plist_bytes(
            binary=binary, port=port,
            public_url=public_url, allowed_hosts=allowed,
        )
    )
    ensure_log_permissions()
    rotate_log_if_needed()

    uid = os.getuid()
    domain = f"gui/{uid}"
    _launchctl("bootout", f"{domain}/{LABEL}")  # replace, don't race
    rc, msg = _launchctl("bootstrap", domain, str(target))
    if rc != 0:
        rc, msg = _launchctl("load", str(target))
    loaded = rc == 0

    # Open the Funnel for the served port.
    frc, fout = _run([ts_bin, "funnel", "--bg", str(int(port))])
    funnel_ok = frc == 0

    return {
        "ok": True,
        "platform": "darwin",
        "tailscale": True,
        "hostname": hostname,
        "public_url": public_url,
        "url": url,
        "owner_code": owner_code,
        "port": int(port),
        "path": str(target),
        "loaded": loaded,
        "funnel": funnel_ok,
        "funnel_message": fout,
        "adopted": adopted,
        "steps": app_steps(url),
        "message": (
            f"Connector live at {url}"
            if loaded and funnel_ok
            else (
                f"Connector configured at {url}, but "
                + (
                    "launchd has not loaded the server yet (loads on next login). "
                    if not loaded else ""
                )
                + ("the Funnel did not open — check `tailscale funnel status`. "
                   if not funnel_ok else "")
            ).strip()
        ),
    }


def _host_of(public_url: str) -> str:
    from urllib.parse import urlparse

    return urlparse(public_url).netloc if public_url else ""


def connector_status(port: int = DEFAULT_PORT) -> dict[str, Any]:
    """Report whether the connector is up: LaunchAgent, Funnel, owner code.

    Never raises; every probe is fenced. ``installed`` answers "is the
    LaunchAgent on disk"; ``loaded`` answers "did launchd accept it";
    ``funnel`` answers "is Tailscale serving the port".
    """
    from memee import oauth

    plat = _platform()
    info: dict[str, Any] = {
        "platform": plat,
        "installed": False,
        "loaded": False,
        "funnel": False,
        "authorized": False,
        "public_url": "",
        "url": "",
        "path": str(plist_path()),
        "log": str(serve_log_path()),
        "supported": plat == "darwin",
        "duplicate_agents": [],
    }

    if plat != "darwin":
        return info

    info["duplicate_agents"] = find_other_serve_agents(port)

    try:
        log_path = serve_log_path()
        info["log_bytes"] = log_path.stat().st_size if log_path.exists() else 0
    except OSError:  # pragma: no cover - defensive
        info["log_bytes"] = 0

    target = plist_path()
    if target.exists():
        info["installed"] = True
        try:
            spec = plistlib.loads(target.read_bytes())
            env = spec.get("EnvironmentVariables") or {}
            pub = env.get("MEMEE_PUBLIC_URL") or ""
            info["public_url"] = pub
            info["url"] = connector_url(pub)
        except Exception:  # pragma: no cover - defensive
            pass
        try:
            rc, _out = _launchctl("print", f"gui/{os.getuid()}/{LABEL}")
            info["loaded"] = rc == 0
        except Exception:  # pragma: no cover - defensive
            pass

    ts_bin = find_tailscale()
    info["tailscale"] = bool(ts_bin)
    if ts_bin:
        try:
            rc, out = _run([ts_bin, "funnel", "status"])
            # `funnel status` exits 0 and prints the served config when a
            # Funnel is up; "No serve config" (or a non-zero rc) means off.
            info["funnel"] = rc == 0 and "no serve config" not in out.lower()
        except Exception:  # pragma: no cover - defensive
            pass

    # Authorized = at least one live OAuth grant in the state store. Best
    # effort — a missing/locked store just reads as "not authorized yet".
    try:
        store = oauth.OAuthStore()
        info["authorized"] = store.count_tokens("access") > 0
        store.close()
    except Exception:  # pragma: no cover - defensive
        pass

    return info


def connector_down(port: int = DEFAULT_PORT) -> dict[str, Any]:
    """Tear the connector down: close the Funnel, unload + remove the agent.

    Idempotent — an already-absent connector is a success, not an error.
    The owner code file is deliberately left in place: taking the
    connector down should not silently invalidate a code the user may have
    written down. Use ``connector_code(rotate=True)`` to change it.
    """
    plat = _platform()
    info: dict[str, Any] = {
        "ok": True,
        "platform": plat,
        "removed": False,
        "funnel_closed": False,
        "path": str(plist_path()),
    }
    if plat != "darwin":
        info["message"] = "Nothing to remove — connector is macOS-only."
        return info

    ts_bin = find_tailscale()
    if ts_bin:
        # `--https=off <port>` withdraws just this port's Funnel.
        frc, _ = _run([ts_bin, "funnel", "--https=off", str(int(port))])
        if frc != 0:
            frc, _ = _run([ts_bin, "funnel", str(int(port)), "off"])
        info["funnel_closed"] = frc == 0

    target = plist_path()
    if target.exists():
        _launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
        _launchctl("unload", str(target))
        try:
            target.unlink()
            info["removed"] = True
        except OSError as exc:
            info["ok"] = False
            info["message"] = f"could not delete {target}: {exc}"
            return info

    info["message"] = (
        "Connector stopped and removed."
        if info["removed"]
        else "No connector was installed."
    )
    return info
