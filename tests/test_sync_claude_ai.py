"""``memee sync`` — Inbox sources: the claude.ai puller and the export watcher.

Everything lands in the staging pen, nothing goes live, and the HTTP layer
is one function (``claude_ai._fetch_json``) that every test here replaces
with an in-memory fake. No network, no Keychain, no ``~/.memee``.
"""

from __future__ import annotations

import json
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from memee import scheduling
from memee.cli import cli
from memee.engine.import_adapters import claude_ai
from memee.storage.models import Memory
from memee.storage.staging import active_memories, staged_memories

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
ORG = "org-1234-5678"


# ── isolation ──────────────────────────────────────────────────────────────


@pytest.fixture
def sync_db(tmp_path, monkeypatch):
    """Fresh DB + cursor file per test; a fake session key so the Keychain is
    never consulted; a frozen clock."""
    db_path = tmp_path / "sync.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    from memee.engine.quality_gate import _invalidate_dedup_cache

    _invalidate_dedup_cache()
    monkeypatch.setenv(claude_ai.SESSION_KEY_ENV, "sk-ant-sid01-test")
    monkeypatch.delenv(claude_ai.ORG_ENV, raising=False)
    monkeypatch.delenv(claude_ai.MAX_ENV, raising=False)
    monkeypatch.setattr(claude_ai, "_now", lambda: NOW)
    monkeypatch.setattr(claude_ai, "_keychain_session_key", lambda: None)
    return db_path


def _session():
    from memee.storage.database import get_session, init_db

    return get_session(init_db())


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _msg(sender, text, minute):
    return {"uuid": f"m-{sender}-{minute}", "sender": sender, "text": text,
            "created_at": _iso(NOW - timedelta(hours=3) + timedelta(minutes=minute))}


def _conversations():
    """Three conversations: a correction (mints an anti-pattern), a work
    session, a personal intro — the same shapes the import tests use."""
    old = NOW - timedelta(hours=2)
    return {
        "c-correction": {
            "uuid": "c-correction", "name": "Uploader retry work",
            "created_at": _iso(old), "updated_at": _iso(old),
            "chat_messages": [
                _msg("human", "Add a retry to the uploader in uploader.py", 1),
                _msg("assistant", "Added a retry loop around requests.post.", 2),
                _msg("human",
                     "No, never call requests.post without a timeout in "
                     "uploader.py — the worker hangs forever and the queue backs up.",
                     3),
                _msg("assistant", "You are right, I set timeout=10 everywhere.", 4),
            ],
        },
        "c-work": {
            "uuid": "c-work", "name": "Designing the billing schema",
            "created_at": _iso(old), "updated_at": _iso(old + timedelta(minutes=5)),
            "chat_messages": [
                # content-block form, as the live API sometimes returns it
                {"uuid": "m1", "sender": "human", "created_at": _iso(old),
                 "content": [{"type": "text", "text":
                              "Help me design the billing schema for the new "
                              "subscriptions feature — invoices, line items, proration."}]},
                {"uuid": "m2", "sender": "assistant", "created_at": _iso(old),
                 "content": [{"type": "text", "text": "Here is a schema with three tables …"},
                             {"type": "tool_use", "name": "x"}]},
            ],
        },
        "c-personal": {
            "uuid": "c-personal", "name": "Intro",
            "created_at": _iso(old), "updated_at": _iso(old + timedelta(minutes=9)),
            "chat_messages": [
                _msg("human", "Hi, my name is Sam and I live in Prague. I prefer concise reviews.", 1),
                _msg("assistant", "Nice to meet you, Tom.", 2),
            ],
        },
    }


class FakeClaudeAi:
    """In-memory stand-in for claude.ai. Records every URL it was asked for."""

    def __init__(self, conversations: dict | None = None, *, fail_status: int | None = None):
        self.conversations = conversations if conversations is not None else _conversations()
        self.fail_status = fail_status
        self.calls: list[str] = []
        self.keys: set[str] = set()

    def __call__(self, url: str, session_key: str):
        self.calls.append(url)
        self.keys.add(session_key)
        if self.fail_status:
            raise claude_ai.ClaudeAiError(
                claude_ai._http_message(self.fail_status, url), status=self.fail_status
            )
        path = url.split("claude.ai", 1)[1]
        if path == "/api/organizations":
            return [{"uuid": ORG, "name": "Sam's org"}]
        m = re.match(r"/api/organizations/([^/]+)/chat_conversations$", path)
        if m:
            assert m.group(1) == ORG
            return [
                {k: v for k, v in c.items() if k != "chat_messages"}
                for c in self.conversations.values()
            ]
        m = re.match(r"/api/organizations/([^/]+)/chat_conversations/([^?]+)\?", path)
        if m:
            uuid = m.group(2)
            assert "tree=True" in path and "rendering_mode=messages" in path
            return self.conversations[uuid]
        raise AssertionError(f"unexpected URL {url}")

    @property
    def detail_calls(self) -> list[str]:
        return [u for u in self.calls if "/chat_conversations/" in u]


@pytest.fixture
def fake_api(monkeypatch):
    fake = FakeClaudeAi()
    monkeypatch.setattr(claude_ai, "_fetch_json", fake)
    monkeypatch.setattr(claude_ai, "SLEEP_BETWEEN_S", 0)
    return fake


# ── not configured ─────────────────────────────────────────────────────────


def test_not_configured_is_a_message_not_an_error(sync_db, monkeypatch, fake_api):
    monkeypatch.delenv(claude_ai.SESSION_KEY_ENV)
    result = CliRunner().invoke(cli, ["sync", "claude-ai"])
    assert result.exit_code == 0, result.output
    assert "not configured" in result.output
    assert "memee.claude-ai" in result.output           # tells the user where the key goes
    assert fake_api.calls == []                         # never touched the network
    assert not claude_ai.cursor_path().exists()

    status = CliRunner().invoke(cli, ["sync", "status"])
    assert status.exit_code == 0
    assert "not configured" in status.output


# ── the pull ───────────────────────────────────────────────────────────────


def test_pull_stages_memories_and_nothing_goes_live(sync_db, fake_api):
    result = CliRunner().invoke(cli, ["sync", "claude-ai"])
    assert result.exit_code == 0, result.output
    assert "3 conversations listed, pulled 3" in result.output

    s = _session()
    staged = staged_memories(s.query(Memory)).all()
    assert len(staged) >= 1
    assert active_memories(s.query(Memory)).count() == 0
    for mem in staged:
        assert mem.source_agent == "import:claude-ai"
        assert claude_ai.SOURCE_TAG in (mem.tags or [])
    assert any("timeout" in m.title.lower() or "timeout" in m.content.lower() for m in staged)

    # The cookie header went out with every request, and only the 3 details
    # were fetched (plus orgs + listing).
    assert fake_api.keys == {"sk-ant-sid01-test"}
    assert len(fake_api.detail_calls) == 3

    cursor = json.loads(claude_ai.cursor_path().read_text())
    assert set(cursor["orgs"][ORG]) == {"c-correction", "c-work", "c-personal"}
    assert cursor["runs"]["last_error"] == ""
    assert "stage list" in result.output


def test_second_run_skips_unchanged_and_fetches_only_the_moved_one(sync_db, fake_api):
    runner = CliRunner()
    assert runner.invoke(cli, ["sync", "claude-ai"]).exit_code == 0
    before = _session().query(Memory).count()
    fake_api.calls.clear()

    # Nothing moved → no detail fetch at all.
    r2 = runner.invoke(cli, ["sync", "claude-ai"])
    assert r2.exit_code == 0, r2.output
    assert fake_api.detail_calls == []
    assert "3 unchanged" in r2.output
    assert "nothing new" in r2.output

    # One conversation gets a new updated_at → exactly that one is fetched.
    fake_api.conversations["c-work"]["updated_at"] = _iso(NOW - timedelta(minutes=30))
    fake_api.calls.clear()
    r3 = runner.invoke(cli, ["sync", "claude-ai"])
    assert r3.exit_code == 0, r3.output
    assert len(fake_api.detail_calls) == 1 and "c-work" in fake_api.detail_calls[0]
    assert "2 unchanged" in r3.output
    # Idempotent through the gate: the same correction did not double up.
    assert _session().query(Memory).count() == before


def test_recently_updated_conversation_waits_for_the_next_run(sync_db, fake_api):
    fake_api.conversations["c-work"]["updated_at"] = _iso(NOW - timedelta(minutes=2))
    result = CliRunner().invoke(cli, ["sync", "claude-ai"])
    assert result.exit_code == 0, result.output
    assert "1 still being written" in result.output
    assert not any("c-work" in u for u in fake_api.detail_calls)
    cursor = json.loads(claude_ai.cursor_path().read_text())
    assert "c-work" not in cursor["orgs"][ORG]          # so it IS picked up later


def test_max_caps_a_run_and_the_rest_waits(sync_db, fake_api):
    result = CliRunner().invoke(cli, ["sync", "claude-ai", "--max", "2"])
    assert result.exit_code == 0, result.output
    assert len(fake_api.detail_calls) == 2
    assert "1 left for next run" in result.output


def test_plan_pull_is_pure_and_newest_first():
    listing = [
        {"uuid": "a", "updated_at": _iso(NOW - timedelta(days=2))},
        {"uuid": "b", "updated_at": _iso(NOW - timedelta(days=1))},
        {"uuid": "c", "updated_at": _iso(NOW - timedelta(minutes=1))},   # too fresh
        {"uuid": "d", "updated_at": _iso(NOW - timedelta(days=3))},     # unchanged
        {"name": "no uuid"},
    ]
    plan = claude_ai.plan_pull(
        listing, {"d": _iso(NOW - timedelta(days=3))}, max_n=50, now=NOW
    )
    assert [r["uuid"] for r in plan.candidates] == ["b", "a"]
    assert plan.recent == 1 and plan.unchanged == 1 and plan.truncated == 0


# ── dry run ────────────────────────────────────────────────────────────────


def test_dry_run_lists_titles_and_writes_nothing(sync_db, fake_api):
    result = CliRunner().invoke(cli, ["sync", "claude-ai", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "would pull 3" in result.output
    assert "Uploader retry work  (4 turns)" in result.output
    assert "Designing the billing schema  (2 turns)" in result.output
    assert "would stage" in result.output
    assert "nothing written" in result.output

    assert _session().query(Memory).count() == 0
    assert not claude_ai.cursor_path().exists()


# ── failures ───────────────────────────────────────────────────────────────


def test_403_is_a_clean_line_and_leaves_the_cursor_alone(sync_db, monkeypatch):
    # Seed a cursor from an earlier good run, then make the API reject us.
    cursor = claude_ai.load_cursor()
    cursor["orgs"][ORG] = {"c-old": "2026-08-01T00:00:00Z"}
    claude_ai.save_cursor(cursor)

    fake = FakeClaudeAi(fail_status=403)
    monkeypatch.setattr(claude_ai, "_fetch_json", fake)

    result = CliRunner().invoke(cli, ["sync", "claude-ai"])
    assert result.exit_code == 1
    assert "HTTP 403" in result.output
    assert "expired" in result.output
    assert "Traceback" not in result.output

    after = json.loads(claude_ai.cursor_path().read_text())
    assert after["orgs"] == {ORG: {"c-old": "2026-08-01T00:00:00Z"}}   # untouched
    assert "HTTP 403" in after["runs"]["last_error"]                   # but remembered
    assert _session().query(Memory).count() == 0

    status = CliRunner().invoke(cli, ["sync", "status"])
    assert status.exit_code == 0
    assert "last error" in status.output and "403" in status.output


def test_network_failure_is_clean_too(sync_db, monkeypatch):
    def boom(url, key):
        raise claude_ai.ClaudeAiError("claude.ai unreachable (timed out)")

    monkeypatch.setattr(claude_ai, "_fetch_json", boom)
    result = CliRunner().invoke(cli, ["sync", "claude-ai"])
    assert result.exit_code == 1
    assert "unreachable" in result.output
    assert "Traceback" not in result.output


def test_fetch_json_maps_http_errors_to_clean_errors(monkeypatch):
    """The real seam: an HTTPError from urllib becomes a ClaudeAiError with
    the status — no traceback, no partial body. Exercised with a stub opener,
    never the network."""
    from urllib import error as urlerror

    def fake_urlopen(req, timeout):
        assert req.get_header("Cookie") == "sessionKey=abc"
        assert req.get_header("Anthropic-client-platform") == "web_claude_ai"
        raise urlerror.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(claude_ai.urlrequest, "urlopen", fake_urlopen)
    with pytest.raises(claude_ai.ClaudeAiError) as exc:
        claude_ai._fetch_json("https://claude.ai/api/organizations", "abc")
    assert exc.value.status == 401
    assert "expired" in str(exc.value)


# ── rollback ───────────────────────────────────────────────────────────────


def test_forget_by_source_removes_what_the_puller_staged(sync_db, fake_api):
    runner = CliRunner()
    assert runner.invoke(cli, ["sync", "claude-ai"]).exit_code == 0
    assert _session().query(Memory).count() >= 1

    result = runner.invoke(
        cli, ["forget", "--source", "import:claude-ai", "--purge", "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert "Purged" in result.output
    assert _session().query(Memory).count() == 0


# ── export watcher ─────────────────────────────────────────────────────────


def _write_export_zip(folder: Path, name: str = "data-2026-09-01-10-00-00.zip") -> Path:
    convs = list(_conversations().values())
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("data-2026-09-01/conversations.json", json.dumps(convs))
        zf.writestr("data-2026-09-01/users.json", "[]")
    return path


def test_export_zip_is_imported_once(sync_db, tmp_path, fake_api):
    downloads = tmp_path / "Downloads"
    _write_export_zip(downloads)
    # A decoy zip without conversations.json must be ignored.
    with zipfile.ZipFile(downloads / "data-other.zip", "w") as zf:
        zf.writestr("readme.txt", "nope")

    runner = CliRunner()
    r1 = runner.invoke(cli, ["sync", "claude-export", "--dir", str(downloads)])
    assert r1.exit_code == 0, r1.output
    assert "imported into staging" in r1.output

    s = _session()
    staged = staged_memories(s.query(Memory)).all()
    assert len(staged) >= 1
    assert active_memories(s.query(Memory)).count() == 0
    assert all(m.source_agent == "import:claude" for m in staged)
    n = s.query(Memory).count()

    r2 = runner.invoke(cli, ["sync", "claude-export", "--dir", str(downloads)])
    assert r2.exit_code == 0, r2.output
    assert "already imported" in r2.output
    assert _session().query(Memory).count() == n
    assert fake_api.calls == []                         # never touched the API

    cursor = json.loads(claude_ai.cursor_path().read_text())
    assert len(cursor["exports"]) == 1
    status = runner.invoke(cli, ["sync", "status"])
    assert "1 export zip(s) imported" in status.output


def test_export_dry_run_writes_nothing(sync_db, tmp_path):
    downloads = tmp_path / "Downloads"
    _write_export_zip(downloads)
    r = CliRunner().invoke(cli, ["sync", "claude-export", "--dir", str(downloads), "--dry-run"])
    assert r.exit_code == 0, r.output
    assert "would stage" in r.output
    assert _session().query(Memory).count() == 0
    assert not claude_ai.cursor_path().exists()


def test_export_missing_is_a_hint(sync_db, tmp_path):
    r = CliRunner().invoke(cli, ["sync", "claude-export", "--dir", str(tmp_path / "nope")])
    assert r.exit_code == 0
    assert "no claude.ai export" in r.output


# ── normalisation ──────────────────────────────────────────────────────────


def test_to_export_record_keeps_prose_drops_tools_and_summary():
    detail = _conversations()["c-work"]
    detail = dict(detail, summary="A one-line recap that must not win over the thread.")
    rec = claude_ai.to_export_record(detail)
    assert rec["uuid"] == "c-work"
    assert "summary" not in rec
    assert [m["sender"] for m in rec["chat_messages"]] == ["human", "assistant"]
    assert rec["chat_messages"][1]["text"] == "Here is a schema with three tables …"

    assert claude_ai.to_export_record({"uuid": "x", "chat_messages": []}) is None
    assert claude_ai.to_export_record({"chat_messages": [_msg("human", "hi", 1)]}) is None

    # The adapter contract round-trips through the Claude export parser.
    convs = claude_ai.load.__module__  # importable adapter
    assert convs.endswith("claude_ai")
    from memee.engine.import_adapters import get_adapter

    assert get_adapter("claude-ai") is claude_ai.load


# ── schedule ───────────────────────────────────────────────────────────────


class FakeScheduler:
    def __init__(self, crontab="__none__"):
        self.crontab = crontab
        self.calls = []

    def __call__(self, args, input_text=None):
        self.calls.append((list(args), input_text))
        if args[:2] == ["crontab", "-l"]:
            if self.crontab == "__none__":
                return 1, "no crontab for tester"
            return 0, self.crontab
        if args[:2] == ["crontab", "-"]:
            self.crontab = (input_text or "").rstrip("\n")
            return 0, ""
        return 0, ""


def test_sync_schedule_darwin_plist_is_hourly(monkeypatch, tmp_path):
    fake = FakeScheduler()
    monkeypatch.setattr(scheduling, "_platform", lambda: "darwin")
    monkeypatch.setattr(scheduling, "_run", fake)
    monkeypatch.setattr(scheduling, "resolve_memee_binary", lambda: "/opt/venv/bin/memee")

    runner = CliRunner()
    r = runner.invoke(cli, ["sync", "schedule", "install"])
    assert r.exit_code == 0, r.output
    plist = scheduling.job_plist_path(scheduling.SYNC_LABEL)
    assert plist.exists()
    import plistlib

    spec = plistlib.loads(plist.read_bytes())
    assert spec["ProgramArguments"] == ["/opt/venv/bin/memee", "sync", "claude-ai"]
    assert spec["StartInterval"] == 3600
    assert spec["StandardOutPath"].endswith("sync-claude-ai.log")
    # The dream plist is a different file — the two jobs never collide.
    assert plist != scheduling.plist_path()

    st = runner.invoke(cli, ["sync", "schedule", "status"])
    assert "every 1h" in st.output

    rm = runner.invoke(cli, ["sync", "schedule", "remove"])
    assert rm.exit_code == 0
    assert not plist.exists()


def test_sync_schedule_linux_cron_line_idempotent(monkeypatch):
    fake = FakeScheduler(crontab="0 3 * * * /x dream # memee-dream")
    monkeypatch.setattr(scheduling, "_platform", lambda: "linux")
    monkeypatch.setattr(scheduling, "_run", fake)
    monkeypatch.setattr(scheduling, "resolve_memee_binary", lambda: "/opt/venv/bin/memee")

    assert scheduling.install_sync_schedule(every_hours=2)["ok"]
    assert scheduling.install_sync_schedule(every_hours=2)["ok"]
    lines = [ln for ln in fake.crontab.splitlines() if ln.strip()]
    ours = [ln for ln in lines if ln.endswith(scheduling.SYNC_CRON_MARKER)]
    assert len(ours) == 1
    assert ours[0].startswith("0 */2 * * * /opt/venv/bin/memee sync claude-ai")
    assert any(ln.endswith("# memee-dream") for ln in lines)     # dream line untouched
    assert scheduling.sync_schedule_status()["schedule"] == "every 2h"
    assert scheduling.uninstall_sync_schedule()["removed"] is True
    assert not any(ln.endswith(scheduling.SYNC_CRON_MARKER) for ln in fake.crontab.splitlines())


# ── the privacy invariant ──────────────────────────────────────────────────


def test_puller_never_reads_a_browser_or_desktop_cookie_store():
    """The credential is opt-in: env var or the operator's own Keychain item.
    No code path may touch Claude Desktop's or a browser's cookie jar."""
    src = Path(claude_ai.__file__).read_text(encoding="utf-8")
    body = "\n".join(
        ln for ln in src.splitlines() if not ln.strip().startswith("#")
    )
    forbidden = [
        "Application Support/Claude", "Application Support/Google",
        "Cookies.binarycookies", "/Cookies", "Local Storage", "leveldb",
        "browser_cookie3", "pycookiecheat", "sqlite3.connect",
    ]
    for needle in forbidden:
        assert needle not in body, f"{needle!r} must not appear in claude_ai.py"
    # The only Keychain read is our own service/account, and it cannot prompt.
    assert 'KEYCHAIN_SERVICE = "memee.claude-ai"' in src
    assert "stdin=subprocess.DEVNULL" in src
    assert "timeout=KEYCHAIN_TIMEOUT_S" in src
