"""``memee doctor`` permission checks + private log creation (memee.perms).

Everything runs on fake files in ``tmp_path``. The secret value is a
sentinel that must never appear in an issue, a message or printed output.
"""

from __future__ import annotations

import os
import plistlib
import stat

import pytest

from memee import perms

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")

SENTINEL = "s3cr3t-SENTINEL-value-do-not-print"


def _mode(p):
    return stat.S_IMODE(p.stat().st_mode)


def _plist(dirpath, name, spec, mode):
    p = dirpath / name
    p.write_bytes(plistlib.dumps(spec))
    os.chmod(p, mode)
    return p


def _serve_spec(env, args=()):
    return {
        "Label": "com.example.memee-serve",
        "ProgramArguments": ["/usr/local/bin/memee", "serve", "--transport", "http", *args],
        "EnvironmentVariables": env,
    }


@pytest.fixture
def dirs(tmp_path):
    home = tmp_path / "memee-home"
    agents = tmp_path / "LaunchAgents"
    home.mkdir()
    agents.mkdir()
    return home, agents


def _scan(dirs, environ=None):
    home, agents = dirs
    return perms.scan_permission_issues(memee_home=home, launch_agents=agents, environ=environ or {})


def _assert_no_secret(issues):
    assert SENTINEL not in repr(issues)


def test_world_readable_plist_with_secret_warns(dirs):
    _plist(dirs[1], "a.plist", _serve_spec({"MEMEE_PATH_SECRET": SENTINEL}), 0o644)
    issues = _scan(dirs)
    hits = [i for i in issues if i["type"] == "plist_secret_perms"]
    assert len(hits) == 1
    assert hits[0]["keys"] == ["MEMEE_PATH_SECRET"]
    assert hits[0]["mode"] == "644"
    _assert_no_secret(issues)


def test_private_plist_with_secret_is_fine(dirs):
    _plist(dirs[1], "a.plist", _serve_spec({"MEMEE_TOKEN": SENTINEL}), 0o600)
    assert not [i for i in _scan(dirs) if i["type"] == "plist_secret_perms"]


def test_secret_on_the_command_line_counts(dirs):
    _plist(dirs[1], "a.plist", _serve_spec({}, ["--path-secret", SENTINEL]), 0o644)
    issues = _scan(dirs)
    assert [i["keys"] for i in issues if i["type"] == "plist_secret_perms"] == [["--path-secret"]]
    _assert_no_secret(issues)


def test_non_secret_keys_and_foreign_plists_are_ignored(dirs):
    # MAX_TOKENS is a limit, not a credential.
    _plist(dirs[1], "a.plist", _serve_spec({"MEMEE_LLM_MAX_TOKENS": "512"}), 0o644)
    # Not a Memee job at all — doctor has no business there.
    _plist(dirs[1], "b.plist", {"Label": "com.other.app", "EnvironmentVariables": {"GITHUB_TOKEN": SENTINEL}}, 0o644)
    (dirs[1] / "broken.plist").write_text("not a plist")
    assert _scan(dirs) == []


def test_path_secret_next_to_oauth_warns(dirs):
    spec = _serve_spec({"MEMEE_PATH_SECRET": SENTINEL, "MEMEE_PUBLIC_URL": "https://myhost.example.ts.net"})
    _plist(dirs[1], "a.plist", spec, 0o600)
    issues = _scan(dirs)
    assert [i["type"] for i in issues] == ["path_secret_with_oauth"]
    _assert_no_secret(issues)


def test_path_secret_alone_or_oauth_alone_is_fine(dirs):
    _plist(dirs[1], "a.plist", _serve_spec({"MEMEE_PATH_SECRET": SENTINEL}), 0o600)
    _plist(dirs[1], "b.plist", _serve_spec({}, ["--public-url", "https://myhost.example.ts.net"]), 0o600)
    assert _scan(dirs) == []


def test_environment_with_both_guards_warns(dirs):
    issues = _scan(dirs, {"MEMEE_PATH_SECRET": SENTINEL, "MEMEE_PUBLIC_URL": "https://x"})
    assert [i["path"] for i in issues] == ["environment"]
    _assert_no_secret(issues)


def test_wide_logs_and_credential_files_warn(dirs):
    home = dirs[0]
    for name, mode in [("learn.log", 0o644), ("drain.log", 0o644), ("dream.log", 0o600),
                       ("oauth-owner-code", 0o640), ("oauth-state.sqlite", 0o600)]:
        f = home / name
        f.write_text(SENTINEL)
        os.chmod(f, mode)
    issues = _scan(dirs)
    got = {(os.path.basename(i["path"]), i["type"]) for i in issues}
    assert got == {
        ("learn.log", "log_perms"),
        ("drain.log", "log_perms"),
        ("oauth-owner-code", "sensitive_file_perms"),
    }
    _assert_no_secret(issues)


def test_append_private_and_touch_private_create_0600(tmp_path):
    log = tmp_path / "sub" / "x.log"
    perms.append_private(log, "line\n")
    assert _mode(log) == 0o600
    other = tmp_path / "y.log"
    perms.touch_private(other)
    assert other.exists() and _mode(other) == 0o600


def test_learn_log_is_created_0600(monkeypatch, tmp_path):
    from memee import cli

    target = tmp_path / ".memee" / "learn.log"
    monkeypatch.setattr(cli, "_learn_log_path", lambda: target)
    cli._learn_log("hello")
    assert target.read_text().endswith("hello\n")
    assert _mode(target) == 0o600


def test_doctor_surfaces_permission_issues_without_values(monkeypatch, dirs, capsys):
    from memee import doctor

    home, agents = dirs
    _plist(agents, "a.plist", _serve_spec({"MEMEE_PATH_SECRET": SENTINEL, "MEMEE_PUBLIC_URL": "https://x"}), 0o644)
    real_scan = perms.scan_permission_issues
    monkeypatch.setattr(
        perms, "scan_permission_issues",
        lambda **kw: real_scan(memee_home=home, launch_agents=agents, environ={}),
    )
    health = doctor.get_permission_health()
    types = sorted(i["type"] for i in health["issues"])
    assert types == ["path_secret_with_oauth", "plist_secret_perms"]
    # What the report prints is the issue message.
    for issue in health["issues"]:
        print(issue["message"])
    out = capsys.readouterr().out
    assert SENTINEL not in out
    assert "MEMEE_PATH_SECRET" in out
