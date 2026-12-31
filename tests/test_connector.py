"""`memee connector` — the one-command mobile connector.

Nothing here touches the real ``launchctl`` or ``tailscale``: both go
through ``connector._run``, which every test replaces with a recorder,
and the platform / binary discovery are monkeypatched too. Assertions
are on the *text* of the plist, the connector URL, the owner code, and
the printed app steps — the parts that have to be right — plus the
tailscale-missing preflight and the status/code/down control flow.
"""

from __future__ import annotations

import json
import plistlib

import pytest

from memee import connector


class FakeRunner:
    """Stand-in for launchctl/tailscale. Records calls, replays canned output."""

    def __init__(self, *, status_json: dict | None = None, funnel_up: bool = True):
        self.calls: list[list[str]] = []
        self._status = status_json if status_json is not None else {
            "Self": {"DNSName": "myhost.example.ts.net."}
        }
        self._funnel_up = funnel_up

    def __call__(self, args, input_text=None):
        self.calls.append(list(args))
        # tailscale status --json
        if args[1:3] == ["status", "--json"]:
            return 0, json.dumps(self._status)
        if args[1:3] == ["funnel", "status"]:
            if self._funnel_up:
                return 0, "https://myhost.example.ts.net (Funnel on)\n  |-- / proxy http://127.0.0.1:7877"
            return 0, "No serve config"
        # tailscale funnel --bg <port>  /  launchctl anything
        return 0, ""

    def called(self, *fragment: str) -> bool:
        return any(list(fragment) == c[: len(fragment)] or fragment[0] in c for c in self.calls)


@pytest.fixture
def darwin(monkeypatch):
    fake = FakeRunner()
    monkeypatch.setattr(connector, "_platform", lambda: "darwin")
    monkeypatch.setattr(connector, "_run", fake)
    monkeypatch.setattr(connector, "find_tailscale", lambda: "/usr/bin/tailscale")
    monkeypatch.setattr(connector, "resolve_memee_binary", lambda: "/opt/venv/bin/memee")
    return fake


# ── pure helpers ──────────────────────────────────────────────────────────


def test_public_url_strips_trailing_dot():
    assert connector.public_url_for("host.tail.ts.net.") == "https://host.tail.ts.net"
    assert connector.public_url_for("https://host.ts.net/") == "https://host.ts.net"
    assert connector.public_url_for("") == ""


def test_connector_url_appends_mcp():
    assert connector.connector_url("https://host.ts.net") == "https://host.ts.net/mcp"
    assert connector.connector_url("") == ""


def test_app_steps_carry_the_url():
    steps = connector.app_steps("https://host.ts.net/mcp")
    joined = "\n".join(steps)
    assert "https://host.ts.net/mcp" in joined
    assert "Connectors" in joined


# ── plist text ─────────────────────────────────────────────────────────────


def test_plist_runs_serve_http_and_keeps_alive():
    spec = plistlib.loads(
        connector.build_plist_bytes(
            binary="/opt/venv/bin/memee", port=7877,
            public_url="https://host.ts.net", allowed_hosts="host.ts.net",
        )
    )
    assert spec["Label"] == "com.memee.serve"
    assert spec["ProgramArguments"] == [
        "/opt/venv/bin/memee", "serve", "--transport", "http",
        "--host", "127.0.0.1", "--port", "7877",
    ]
    # A long-lived server, not a nightly batch: it must survive a reboot
    # and a crash.
    assert spec["RunAtLoad"] is True
    assert spec["KeepAlive"] is True
    # Bounds the respawn rate when the job can't bind (duplicate agent,
    # port taken) — without it launchd's default cadence crash-loops.
    assert spec["ThrottleInterval"] == connector.THROTTLE_INTERVAL_SECONDS
    env = spec["EnvironmentVariables"]
    assert env["MEMEE_PUBLIC_URL"] == "https://host.ts.net"
    assert env["MEMEE_ALLOWED_HOSTS"] == "host.ts.net"
    # The owner code is never in the plist — the served process reads it
    # from ~/.memee/oauth-owner-code.
    assert "MEMEE_OWNER_CODE" not in env


def test_plist_absolute_binary_only():
    # The default "memee" bare name would never resolve under launchd; the
    # up() flow always passes an absolute path from resolve_memee_binary.
    spec = plistlib.loads(connector.build_plist_bytes(binary="/abs/memee"))
    assert spec["ProgramArguments"][0] == "/abs/memee"


# ── tailscale hostname discovery ───────────────────────────────────────────


def test_hostname_from_status_json(darwin):
    assert connector.tailscale_hostname("/usr/bin/tailscale") == "myhost.example.ts.net"


def test_hostname_falls_back_to_dns_status(monkeypatch):
    calls = {"n": 0}

    def fake_run(args, input_text=None):
        if args[1:3] == ["status", "--json"]:
            return 1, "not running"
        if args[1:3] == ["dns", "status"]:
            return 0, "Resolvers: 1.1.1.1\nMagicDNS name: laptop.tailnet.ts.net."
        return 0, ""

    monkeypatch.setattr(connector, "_run", fake_run)
    assert connector.tailscale_hostname("/usr/bin/tailscale") == "laptop.tailnet.ts.net"


# ── preflight when tailscale is missing ────────────────────────────────────


def test_up_preflight_tailscale_missing(monkeypatch):
    monkeypatch.setattr(connector, "_platform", lambda: "darwin")
    monkeypatch.setattr(connector, "find_tailscale", lambda: None)
    result = connector.connector_up()
    assert result["ok"] is False
    assert result["tailscale"] is False
    assert "brew install --cask tailscale" in result["message"]


def test_up_non_darwin_is_declined(monkeypatch):
    monkeypatch.setattr(connector, "_platform", lambda: "linux")
    result = connector.connector_up()
    assert result["ok"] is False
    assert "macOS-only" in result["message"]


# ── the happy path ─────────────────────────────────────────────────────────


def test_up_writes_plist_opens_funnel_and_returns_url(darwin, monkeypatch):
    result = connector.connector_up(port=7877)
    assert result["ok"] is True
    assert result["url"] == "https://myhost.example.ts.net/mcp"
    assert result["public_url"] == "https://myhost.example.ts.net"
    assert result["owner_code"]  # a real code was read/created
    assert result["loaded"] is True
    assert result["funnel"] is True
    # The plist really landed on disk (the isolated HOME).
    assert connector.plist_path().exists()
    spec = plistlib.loads(connector.plist_path().read_bytes())
    assert spec["EnvironmentVariables"]["MEMEE_PUBLIC_URL"] == (
        "https://myhost.example.ts.net"
    )
    # The Funnel was opened for the served port.
    assert any(
        c[:2] == ["/usr/bin/tailscale", "funnel"] and "7877" in c
        for c in darwin.calls
    )
    # And launchctl was asked to load it.
    assert any(c[0] == "launchctl" and "bootstrap" in c for c in darwin.calls)
    # Steps name the paste URL.
    assert any("https://myhost.example.ts.net/mcp" in s for s in result["steps"])


def test_up_owner_code_matches_oauth_module(darwin):
    from memee import oauth

    result = connector.connector_up()
    # The code the connector prints is byte-for-byte the one the consent
    # page will check — same file, same function.
    assert result["owner_code"] == oauth.ensure_owner_code()


def test_up_reports_no_tailnet_name(monkeypatch):
    monkeypatch.setattr(connector, "_platform", lambda: "darwin")
    monkeypatch.setattr(connector, "find_tailscale", lambda: "/usr/bin/tailscale")
    monkeypatch.setattr(connector, "resolve_memee_binary", lambda: "/opt/memee")
    monkeypatch.setattr(connector, "_run", lambda args, input_text=None: (1, ""))
    result = connector.connector_up()
    assert result["ok"] is False
    assert "no tailnet name" in result["message"]


# ── status ─────────────────────────────────────────────────────────────────


def test_status_before_up_is_all_false(monkeypatch):
    monkeypatch.setattr(connector, "_platform", lambda: "darwin")
    monkeypatch.setattr(connector, "find_tailscale", lambda: None)
    monkeypatch.setattr(connector, "_run", lambda args, input_text=None: (1, ""))
    info = connector.connector_status()
    assert info["installed"] is False
    assert info["loaded"] is False
    assert info["funnel"] is False


def test_status_after_up(darwin):
    connector.connector_up()
    info = connector.connector_status()
    assert info["installed"] is True
    assert info["loaded"] is True
    assert info["funnel"] is True
    assert info["url"] == "https://myhost.example.ts.net/mcp"


# ── code (read + rotate) ───────────────────────────────────────────────────


def test_code_reads_existing(darwin):
    from memee import oauth

    existing = oauth.ensure_owner_code()
    assert connector.connector_code() == existing


def test_code_rotate_changes_it(darwin):
    from memee import oauth

    before = oauth.ensure_owner_code()
    after = connector.connector_code(rotate=True)
    assert after and after != before
    # And the on-disk file now holds the new one.
    assert oauth.ensure_owner_code() == after


def test_code_rotate_refuses_env_pin(monkeypatch):
    from memee import oauth

    monkeypatch.setenv(oauth.OWNER_CODE_ENV, "an-explicit-owner-code-value")
    with pytest.raises(RuntimeError):
        connector.connector_code(rotate=True)


# ── down ───────────────────────────────────────────────────────────────────


def test_down_removes_plist_and_closes_funnel(darwin):
    connector.connector_up()
    assert connector.plist_path().exists()
    result = connector.connector_down()
    assert result["ok"] is True
    assert result["removed"] is True
    assert not connector.plist_path().exists()
    assert any(
        c[0] == "/usr/bin/tailscale" and "funnel" in c for c in darwin.calls
    )


def test_down_when_absent_is_success(darwin):
    result = connector.connector_down()
    assert result["ok"] is True
    assert result["removed"] is False
    assert "No connector" in result["message"]


# ── connector.log: 0600 + rotation ────────────────────────────────────────


def test_up_creates_log_0600(darwin):
    import stat

    connector.connector_up()
    mode = stat.S_IMODE(connector.serve_log_path().stat().st_mode)
    assert mode == 0o600


def test_ensure_log_permissions_tightens_an_existing_loose_log(darwin):
    import stat

    log = connector.serve_log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("pre-existing, loosely permissioned\n")
    log.chmod(0o644)

    connector.ensure_log_permissions()
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


def test_rotate_log_if_needed_caps_size_and_keeps_a_tail(darwin):
    log = connector.serve_log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("A" * 1000 + "TAIL-MARKER" + "B" * 1000)

    rotated = connector.rotate_log_if_needed(max_bytes=500)
    assert rotated is True
    assert log.stat().st_size <= 500 + 200  # rotation banner adds a little
    assert "TAIL-MARKER" in log.read_text() or "B" * 100 in log.read_text()


def test_rotate_log_if_needed_is_a_noop_under_the_cap(darwin):
    log = connector.serve_log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("small")

    assert connector.rotate_log_if_needed(max_bytes=10_000_000) is False
    assert log.read_text() == "small"


def test_rotate_log_if_needed_missing_file_is_a_noop():
    assert connector.rotate_log_if_needed() is False


def test_up_rotates_an_oversized_log(darwin):
    log = connector.serve_log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b"x" * (connector.LOG_MAX_BYTES + 1000))

    connector.connector_up()
    assert log.stat().st_size < connector.LOG_MAX_BYTES


# ── duplicate LaunchAgent detection ───────────────────────────────────────


def _write_other_agent_plist(monkeypatch, *, label="com.tom.memee-serve", port=7877):
    d = connector.launch_agents_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{label}.plist"
    path.write_bytes(plistlib.dumps({
        "Label": label,
        "ProgramArguments": [
            "/opt/venv/bin/memee", "serve", "--transport", "http",
            "--host", "127.0.0.1", "--port", str(port),
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
    }))
    return path


def test_find_other_serve_agents_matches_same_port(darwin):
    _write_other_agent_plist(darwin, label="com.tom.memee-serve", port=7877)
    found = connector.find_other_serve_agents(7877)
    assert [f["label"] for f in found] == ["com.tom.memee-serve"]


def test_find_other_serve_agents_ignores_different_port(darwin):
    _write_other_agent_plist(darwin, label="com.tom.memee-serve", port=9999)
    assert connector.find_other_serve_agents(7877) == []


def test_find_other_serve_agents_ignores_our_own_label(darwin):
    connector.connector_up(port=7877)
    assert connector.find_other_serve_agents(7877) == []


def test_find_other_serve_agents_ignores_non_serve_jobs(darwin):
    d = connector.launch_agents_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "com.example.other.plist").write_bytes(plistlib.dumps({
        "Label": "com.example.other",
        "ProgramArguments": ["/usr/bin/true"],
    }))
    assert connector.find_other_serve_agents(7877) == []


def test_find_other_serve_agents_survives_a_garbage_plist(darwin):
    d = connector.launch_agents_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "com.example.broken.plist").write_bytes(b"not a plist")
    assert connector.find_other_serve_agents(7877) == []


def test_up_refuses_when_a_duplicate_agent_is_serving_the_port(darwin):
    _write_other_agent_plist(darwin, label="com.tom.memee-serve", port=7877)
    result = connector.connector_up(port=7877)
    assert result["ok"] is False
    assert "com.tom.memee-serve" in result["message"]
    assert "--adopt" in result["message"]
    assert not connector.plist_path().exists()  # refused before writing anything


def test_up_adopt_bootouts_the_duplicate_then_proceeds(darwin):
    _write_other_agent_plist(darwin, label="com.tom.memee-serve", port=7877)
    result = connector.connector_up(port=7877, adopt=True)
    assert result["ok"] is True
    assert result["adopted"] == ["com.tom.memee-serve"]
    assert any(
        "bootout" in c and "com.tom.memee-serve" in " ".join(c)
        for c in darwin.calls
    )
    assert connector.plist_path().exists()


def test_status_reports_duplicate_agents(darwin):
    connector.connector_up(port=7877)
    _write_other_agent_plist(darwin, label="com.tom.memee-serve", port=7877)
    info = connector.connector_status(port=7877)
    assert [d["label"] for d in info["duplicate_agents"]] == ["com.tom.memee-serve"]


def test_status_reports_log_bytes(darwin):
    connector.connector_up()
    connector.serve_log_path().write_text("hello")
    info = connector.connector_status()
    assert info["log_bytes"] == len("hello")


# ── CLI: connector status warns, connector rotate-code ────────────────────


def test_cli_connector_status_warns_about_duplicates(darwin, monkeypatch):
    from click.testing import CliRunner
    from memee.cli import cli

    connector.connector_up(port=7877)
    _write_other_agent_plist(darwin, label="com.tom.memee-serve", port=7877)

    result = CliRunner().invoke(cli, ["connector", "status"])
    assert result.exit_code == 0, result.output
    assert "com.tom.memee-serve" in result.output
    assert "--adopt" in result.output


def test_cli_connector_up_adopt_flag(darwin):
    from click.testing import CliRunner
    from memee.cli import cli

    _write_other_agent_plist(darwin, label="com.tom.memee-serve", port=7877)
    result = CliRunner().invoke(cli, ["connector", "up", "--adopt"])
    assert result.exit_code == 0, result.output
    assert "com.tom.memee-serve" in result.output


def test_cli_connector_rotate_code_changes_it(darwin):
    from click.testing import CliRunner
    from memee.cli import cli
    from memee import oauth

    before = oauth.ensure_owner_code()
    result = CliRunner().invoke(cli, ["connector", "rotate-code"])
    assert result.exit_code == 0, result.output
    after = oauth.ensure_owner_code()
    assert after != before
    assert after in result.output
