"""Nightly-dream scheduling: plist payload, cron line, idempotence, removal.

Nothing here touches the real ``launchctl`` or ``crontab`` — both go
through ``scheduling._run``, which every test replaces with a recorder.
The assertions are on the *text* the module would hand the scheduler,
which is the part that has to be right; whether launchd accepts a valid
plist is launchd's problem, not this suite's.
"""

from __future__ import annotations

import plistlib

import pytest

from memee import scheduling


class FakeScheduler:
    """Stand-in for launchctl/crontab. Records calls, replays a crontab."""

    def __init__(self, crontab: str = "", rc: int = 0):
        self.crontab = crontab
        self.rc = rc
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, args, input_text=None):
        self.calls.append((list(args), input_text))
        if args[:2] == ["crontab", "-l"]:
            if self.crontab == "__none__":
                return 1, "no crontab for tester"
            return 0, self.crontab
        if args[:2] == ["crontab", "-"]:
            self.crontab = (input_text or "").rstrip("\n")
            return self.rc, ""
        return self.rc, ""

    def crontab_lines(self) -> list[str]:
        return [ln for ln in self.crontab.splitlines() if ln.strip()]


@pytest.fixture
def darwin(monkeypatch):
    fake = FakeScheduler()
    monkeypatch.setattr(scheduling, "_platform", lambda: "darwin")
    monkeypatch.setattr(scheduling, "_run", fake)
    monkeypatch.setattr(scheduling, "resolve_memee_binary", lambda: "/opt/venv/bin/memee")
    return fake


@pytest.fixture
def linux(monkeypatch):
    fake = FakeScheduler(crontab="__none__")
    monkeypatch.setattr(scheduling, "_platform", lambda: "linux")
    monkeypatch.setattr(scheduling, "_run", fake)
    monkeypatch.setattr(scheduling, "resolve_memee_binary", lambda: "/opt/venv/bin/memee")
    return fake


# ── payload shape ──


class TestPlistContent:
    def test_calendar_interval_and_program(self):
        spec = scheduling.build_plist(binary="/opt/venv/bin/memee")
        assert spec["Label"] == "com.memee.dream"
        assert spec["ProgramArguments"] == ["/opt/venv/bin/memee", "dream"]
        assert spec["StartCalendarInterval"] == {"Hour": 3, "Minute": 30}

    def test_run_at_load_is_false(self):
        """Dream is a nightly batch, not a login tax."""
        assert scheduling.build_plist()["RunAtLoad"] is False

    def test_logs_to_memee_home(self):
        spec = scheduling.build_plist()
        assert spec["StandardOutPath"].endswith("/.memee/dream.log")
        assert spec["StandardErrorPath"] == spec["StandardOutPath"]

    def test_binary_path_is_absolute(self):
        """launchd's PATH is near-empty; a bare name would never resolve."""
        spec = scheduling.build_plist(binary="/opt/venv/bin/memee")
        assert spec["ProgramArguments"][0].startswith("/")

    def test_bytes_round_trip(self):
        payload = scheduling.build_plist_bytes(hour=4, minute=5, binary="/x/memee")
        parsed = plistlib.loads(payload)
        assert parsed["StartCalendarInterval"] == {"Hour": 4, "Minute": 5}


class TestCronLine:
    def test_shape(self):
        line = scheduling.build_cron_line(binary="/opt/venv/bin/memee")
        assert line.startswith("30 3 * * * /opt/venv/bin/memee dream ")
        assert line.endswith(scheduling.CRON_MARKER)
        assert ">> " in line and "2>&1" in line

    def test_custom_time(self):
        line = scheduling.build_cron_line(hour=23, minute=7, binary="/x/memee")
        assert line.startswith("7 23 * * * ")


# ── install / uninstall / status, macOS ──


class TestDarwinInstall:
    def test_writes_plist_and_bootstraps(self, darwin):
        result = scheduling.install_dream_schedule()
        assert result["ok"] is True
        assert result["schedule"] == "03:30"

        target = scheduling.plist_path()
        assert target.exists()
        spec = plistlib.loads(target.read_bytes())
        assert spec["ProgramArguments"] == ["/opt/venv/bin/memee", "dream"]

        verbs = [c[0][:2] for c in darwin.calls]
        assert ["launchctl", "bootout"] in verbs
        assert ["launchctl", "bootstrap"] in verbs

    def test_idempotent(self, darwin):
        first = scheduling.install_dream_schedule()
        payload_a = scheduling.plist_path().read_bytes()
        second = scheduling.install_dream_schedule()
        payload_b = scheduling.plist_path().read_bytes()

        assert first["ok"] and second["ok"]
        assert payload_a == payload_b
        # One plist on disk, however many times you ask.
        assert len(list(scheduling.launch_agents_dir().glob("*.plist"))) == 1

    def test_status_reports_installed_and_loaded(self, darwin):
        assert scheduling.dream_schedule_status()["installed"] is False
        scheduling.install_dream_schedule(hour=2, minute=15)
        status = scheduling.dream_schedule_status()
        assert status["installed"] is True
        assert status["loaded"] is True  # fake launchctl print returns rc 0
        assert status["schedule"] == "02:15"
        assert status["binary"] == "/opt/venv/bin/memee"

    def test_status_notices_plist_launchd_refused(self, darwin, monkeypatch):
        scheduling.install_dream_schedule()

        def refuse(args, input_text=None):
            return (1, "not loaded") if args[:2] == ["launchctl", "print"] else (0, "")

        monkeypatch.setattr(scheduling, "_run", refuse)
        status = scheduling.dream_schedule_status()
        assert status["installed"] is True
        assert status["loaded"] is False

    def test_uninstall_removes_plist(self, darwin):
        scheduling.install_dream_schedule()
        result = scheduling.uninstall_dream_schedule()
        assert result["ok"] and result["removed"] is True
        assert not scheduling.plist_path().exists()

    def test_uninstall_when_absent_is_success(self, darwin):
        result = scheduling.uninstall_dream_schedule()
        assert result["ok"] is True
        assert result["removed"] is False

    def test_missing_binary_refuses(self, darwin, monkeypatch):
        monkeypatch.setattr(scheduling, "resolve_memee_binary", lambda: None)
        result = scheduling.install_dream_schedule()
        assert result["ok"] is False
        assert "pipx" in result["message"]
        assert not scheduling.plist_path().exists()


# ── install / uninstall / status, Linux ──


class TestLinuxInstall:
    def test_appends_marked_line_to_empty_crontab(self, linux):
        result = scheduling.install_dream_schedule()
        assert result["ok"] is True
        assert linux.crontab_lines() == [result["line"]]
        assert result["line"].endswith(scheduling.CRON_MARKER)

    def test_preserves_foreign_entries(self, linux):
        linux.crontab = "0 * * * * /usr/bin/backup.sh\n@reboot /usr/bin/tunnel"
        scheduling.install_dream_schedule()
        lines = linux.crontab_lines()
        assert "0 * * * * /usr/bin/backup.sh" in lines
        assert "@reboot /usr/bin/tunnel" in lines
        assert sum(1 for ln in lines if ln.endswith(scheduling.CRON_MARKER)) == 1

    def test_idempotent_no_duplicate_lines(self, linux):
        scheduling.install_dream_schedule()
        scheduling.install_dream_schedule()
        scheduling.install_dream_schedule()
        marked = [
            ln for ln in linux.crontab_lines() if ln.endswith(scheduling.CRON_MARKER)
        ]
        assert len(marked) == 1

    def test_reinstall_updates_the_time(self, linux):
        scheduling.install_dream_schedule()
        scheduling.install_dream_schedule(hour=1, minute=5)
        marked = [
            ln for ln in linux.crontab_lines() if ln.endswith(scheduling.CRON_MARKER)
        ]
        assert len(marked) == 1
        assert marked[0].startswith("5 1 * * * ")

    def test_status_parses_time(self, linux):
        assert scheduling.dream_schedule_status()["installed"] is False
        scheduling.install_dream_schedule(hour=4, minute=45)
        status = scheduling.dream_schedule_status()
        assert status["installed"] is True
        assert status["schedule"] == "04:45"
        assert status["entries"] == 1

    def test_uninstall_leaves_foreign_entries(self, linux):
        linux.crontab = "0 * * * * /usr/bin/backup.sh"
        scheduling.install_dream_schedule()
        result = scheduling.uninstall_dream_schedule()
        assert result["ok"] and result["removed"] is True
        assert linux.crontab_lines() == ["0 * * * * /usr/bin/backup.sh"]

    def test_uninstall_when_absent(self, linux):
        linux.crontab = "0 * * * * /usr/bin/backup.sh"
        result = scheduling.uninstall_dream_schedule()
        assert result["ok"] is True
        assert result["removed"] is False

    def test_crontab_unavailable_is_reported_not_raised(self, monkeypatch):
        monkeypatch.setattr(scheduling, "_platform", lambda: "linux")
        monkeypatch.setattr(
            scheduling, "_run", lambda args, input_text=None: (127, "crontab unavailable")
        )
        monkeypatch.setattr(scheduling, "resolve_memee_binary", lambda: "/x/memee")
        result = scheduling.install_dream_schedule()
        assert result["ok"] is False
        assert "crontab" in result["message"]


# ── unsupported platform ──


class TestWindows:
    def test_install_is_a_hint_only(self, monkeypatch):
        calls = []
        monkeypatch.setattr(scheduling, "_platform", lambda: "win32")
        monkeypatch.setattr(
            scheduling, "_run", lambda args, input_text=None: calls.append(args) or (0, "")
        )
        result = scheduling.install_dream_schedule()
        assert result["ok"] is False
        assert "schtasks" in result["message"]
        assert calls == []  # nothing was executed

    def test_status_says_unsupported(self, monkeypatch):
        monkeypatch.setattr(scheduling, "_platform", lambda: "win32")
        status = scheduling.dream_schedule_status()
        assert status["supported"] is False
        assert status["installed"] is False


# ── doctor + installer integration ──


class TestDoctorIntegration:
    def test_reports_schedule_state(self, monkeypatch):
        from memee import doctor

        monkeypatch.setattr(scheduling, "_platform", lambda: "darwin")
        monkeypatch.setattr(scheduling, "_run", FakeScheduler())
        monkeypatch.setattr(
            scheduling, "resolve_memee_binary", lambda: "/opt/venv/bin/memee"
        )

        assert doctor.get_schedule_health()["installed"] is False
        scheduling.install_dream_schedule()
        health = doctor.get_schedule_health()
        assert health["installed"] is True
        assert health["schedule"] == "03:30"

    def test_stale_hypotheses_issue_names_the_schedule_fix(self, monkeypatch):
        """Doctor attributes stale knowledge to the missing schedule."""
        from memee import doctor

        monkeypatch.setattr(doctor, "detect_ai_tools", lambda: [])
        monkeypatch.setattr(doctor, "get_db_health", lambda: {"exists": True, "memories": 0, "embedded": 0})
        monkeypatch.setattr(doctor, "get_rerank_health", lambda: {"enabled": False})
        monkeypatch.setattr(doctor, "get_install_health", lambda: {"multi": False, "count": 1, "installs": []})
        monkeypatch.setattr(doctor, "_update_status_for_report", lambda: {})
        monkeypatch.setattr(doctor, "detect_duplicate_memee_hooks", lambda: [])
        monkeypatch.setattr(
            doctor, "get_knowledge_health", lambda: {"stale_hypotheses": 42}
        )
        monkeypatch.setattr(
            doctor, "get_schedule_health",
            lambda: {"installed": False, "supported": True, "platform": "darwin"},
        )

        results = doctor.run_doctor(auto_fix=False, install_hooks=False)
        types = [i["type"] for i in results["issues"]]
        assert "dream_not_scheduled" in types
        msg = next(i["message"] for i in results["issues"] if i["type"] == "dream_not_scheduled")
        assert "dream-schedule install" in msg

    def test_no_issue_when_scheduled(self, monkeypatch):
        from memee import doctor

        monkeypatch.setattr(doctor, "detect_ai_tools", lambda: [])
        monkeypatch.setattr(doctor, "get_db_health", lambda: {"exists": True, "memories": 0, "embedded": 0})
        monkeypatch.setattr(doctor, "get_rerank_health", lambda: {"enabled": False})
        monkeypatch.setattr(doctor, "get_install_health", lambda: {"multi": False, "count": 1, "installs": []})
        monkeypatch.setattr(doctor, "_update_status_for_report", lambda: {})
        monkeypatch.setattr(doctor, "detect_duplicate_memee_hooks", lambda: [])
        monkeypatch.setattr(
            doctor, "get_knowledge_health", lambda: {"stale_hypotheses": 42}
        )
        monkeypatch.setattr(
            doctor, "get_schedule_health",
            lambda: {"installed": True, "supported": True, "schedule": "03:30"},
        )

        results = doctor.run_doctor(auto_fix=False, install_hooks=False)
        assert "dream_not_scheduled" not in [i["type"] for i in results["issues"]]

    def test_fix_schedule_installs_when_asked(self, monkeypatch, darwin):
        from memee import doctor

        monkeypatch.setattr(doctor, "detect_ai_tools", lambda: [])
        monkeypatch.setattr(doctor, "get_db_health", lambda: {"exists": True, "memories": 0, "embedded": 0})
        monkeypatch.setattr(doctor, "get_rerank_health", lambda: {"enabled": False})
        monkeypatch.setattr(doctor, "get_install_health", lambda: {"multi": False, "count": 1, "installs": []})
        monkeypatch.setattr(doctor, "_update_status_for_report", lambda: {})
        monkeypatch.setattr(doctor, "detect_duplicate_memee_hooks", lambda: [])
        monkeypatch.setattr(doctor, "get_knowledge_health", lambda: {"stale_hypotheses": 42})

        results = doctor.run_doctor(
            auto_fix=False, install_hooks=False, fix_schedule=True
        )
        assert "dream_schedule" in results["fixed"]
        assert scheduling.plist_path().exists()
        assert "dream_not_scheduled" not in [i["type"] for i in results["issues"]]

    def test_auto_fix_alone_never_writes_a_scheduler_entry(self, monkeypatch, darwin):
        """auto_fix repairs configs; it does not install background jobs."""
        from memee import doctor

        monkeypatch.setattr(doctor, "detect_ai_tools", lambda: [])
        monkeypatch.setattr(doctor, "get_db_health", lambda: {"exists": True, "memories": 0, "embedded": 0})
        monkeypatch.setattr(doctor, "get_rerank_health", lambda: {"enabled": False})
        monkeypatch.setattr(doctor, "get_install_health", lambda: {"multi": False, "count": 1, "installs": []})
        monkeypatch.setattr(doctor, "_update_status_for_report", lambda: {})
        monkeypatch.setattr(doctor, "detect_duplicate_memee_hooks", lambda: [])
        monkeypatch.setattr(doctor, "get_knowledge_health", lambda: {"stale_hypotheses": 42})

        doctor.run_doctor(auto_fix=True, install_hooks=False)
        assert not scheduling.plist_path().exists()


class TestInstallerStep:
    def test_default_yes_installs(self, monkeypatch, darwin):
        from memee import installer

        monkeypatch.setattr("builtins.input", lambda *_a: "")
        result = installer._schedule_dream_step()
        assert result["ok"] is True
        assert scheduling.plist_path().exists()

    def test_declining_writes_nothing(self, monkeypatch, darwin):
        from memee import installer

        monkeypatch.setattr("builtins.input", lambda *_a: "n")
        assert installer._schedule_dream_step() == {}
        assert not scheduling.plist_path().exists()

    def test_dry_run_writes_nothing(self, monkeypatch, darwin):
        from memee import installer

        monkeypatch.setattr("builtins.input", lambda *_a: "y")
        result = installer._schedule_dream_step(dry_run=True)
        assert result["dry_run"] is True
        assert not scheduling.plist_path().exists()

    def test_already_scheduled_skips_the_prompt(self, monkeypatch, darwin):
        from memee import installer

        scheduling.install_dream_schedule()

        def explode(*_a):
            raise AssertionError("should not prompt when already scheduled")

        monkeypatch.setattr("builtins.input", explode)
        result = installer._schedule_dream_step()
        assert result["ok"] is True
        assert result["installed"] is True

    def test_non_interactive_stdin_takes_the_default(self, monkeypatch, darwin):
        from memee import installer

        def eof(*_a):
            raise EOFError

        monkeypatch.setattr("builtins.input", eof)
        assert installer._schedule_dream_step()["ok"] is True
