"""``memee learn --catch-up`` — mine the transcripts SessionEnd never saw.

SessionEnd fires only on a clean exit. On the real machine 61 transcripts
were written in eight days and the hook ran four times; the rest were never
mined — citations unconfirmed, corrections lost, no episode. The catch-up
walks the transcript directory at the next session start, bounded and
silent, and a registry keeps it from re-mining what the hook handled.

Everything here builds transcripts under ``tmp_path`` and points discovery
at them; the real ``~/.claude`` and ``~/.memee`` are never touched.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from memee.cli import cli
from memee.engine import transcript as transcript_mod
from memee.engine.transcript import (
    catch_up,
    discover_transcripts,
    is_registered,
    load_registry,
    mark_transcript_mined,
)
from memee.storage.models import ContextBlob, Episode, Memory


# ── Synthetic transcripts ───────────────────────────────────────────────


def _line(role: str, text, **extra) -> str:
    payload = {"type": role, "message": {"role": role, "content": text}}
    payload.update(extra)
    return json.dumps(payload)


def _session_lines(sid: str, cwd: str, topic: str) -> list[str]:
    """A real-looking session: two prose user turns, a correction, a
    marker and a handoff — enough for memories AND an episode."""
    return [
        _line("user", f"Add a retry to the {topic} uploader in uploader.py",
              sessionId=sid, cwd=cwd),
        _line("assistant", [
            {"type": "text",
             "text": f"Added a retry loop around requests.post in the {topic} "
                     "uploader and wired a regression test for it."},
        ]),
        _line("user",
              f"No, never call requests.post without a timeout in the {topic} "
              "uploader — the worker hangs forever and the queue backs up "
              "behind it."),
        _line("assistant", [
            {"type": "text",
             "text": "You are right. I set timeout=10 on every requests.post "
                     f"call in the {topic} uploader and added a regression test."},
        ]),
        _line("user",
              f"memee: pytest fixtures for the {topic} suite that touch $HOME "
              "must redirect it to tmp_path, otherwise the suite writes into "
              "the developer's real home directory and corrupts the ledger."),
        _line("assistant", [
            {"type": "text",
             "text": "Done for now. Next steps: the retry backoff is still "
                     "linear and the integration test for the queue drain is "
                     "not written yet. Pick up in uploader.py around line 120."},
        ]),
    ]


NOW = datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc)


def _set_age(path: Path, age: timedelta, *, now: datetime = NOW) -> None:
    ts = (now - age).timestamp()
    os.utime(path, (ts, ts))


def _write_session(root: Path, slug: str, sid: str, *, age: timedelta,
                   topic: str | None = None, now: datetime = NOW) -> Path:
    """Engine tests pin ``now`` to :data:`NOW`; CLI tests cannot inject a
    clock, so they date files against the real one (``now=_real_now()``)."""
    project_dir = root / slug
    project_dir.mkdir(parents=True, exist_ok=True)
    path = project_dir / f"{sid}.jsonl"
    lines = _session_lines(sid, f"/work/{slug}", topic or sid)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _set_age(path, age, now=now)
    return path


def _real_now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def root(tmp_path) -> Path:
    r = tmp_path / "projects"
    r.mkdir()
    return r


@pytest.fixture
def registry_file(tmp_path) -> Path:
    return tmp_path / "memee-home" / "learn-registry.json"


@pytest.fixture
def logged() -> list[str]:
    return []


def _run(session, *, root, registry_file, logged, **kw):
    kw.setdefault("now", NOW)
    kw.setdefault("budget_seconds", 30.0)
    return catch_up(
        session, root=root, registry_file=registry_file,
        log=logged.append, **kw,
    )


# ── Selection: old vs fresh vs registered ───────────────────────────────


def test_only_old_unregistered_transcripts_are_mined(
    session, root, registry_file, logged
):
    old_a = _write_session(root, "proj-a", "sess-a", age=timedelta(days=6))
    old_b = _write_session(root, "proj-b", "sess-b", age=timedelta(days=2))
    fresh = _write_session(root, "proj-c", "sess-c", age=timedelta(minutes=3))
    done = _write_session(root, "proj-d", "sess-d", age=timedelta(days=1))
    # ``done`` was handled by the SessionEnd hook already.
    mark_transcript_mined(done, session_id="sess-d", turns=6,
                          registry_file=registry_file)

    report = _run(session, root=root, registry_file=registry_file, logged=logged)

    mined = [Path(m["path"]) for m in report["mined"]]
    assert mined == [old_a, old_b]          # oldest first
    assert report["skipped_fresh"] == 1
    assert report["skipped_registered"] == 1
    assert report["remaining"] == 0

    reg = load_registry(registry_file)["transcripts"]
    assert set(reg) == {str(old_a), str(old_b), str(done)}
    for p in (old_a, old_b):
        entry = reg[str(p)]
        assert entry["session_id"] == p.stem
        assert entry["turns"] == 6
        assert entry["mined_at"].startswith("2026-09-10")
        assert entry["size"] == p.stat().st_size
    assert str(fresh) not in reg
    # Registry file is private: it lists every transcript on the machine.
    assert (registry_file.stat().st_mode & 0o777) == 0o600

    # The real miner ran: memories, a handoff and one episode per session.
    assert session.query(Episode).count() == 2
    assert session.query(ContextBlob).count() == 2
    assert session.query(Memory).count() >= 2

    # learn.log format: one line per file + the summary line.
    per_file = [ln for ln in logged if ln.startswith("catch-up sess-")]
    assert len(per_file) == 2
    assert all("memee learn: transcript 6 turns" in ln for ln in per_file)
    assert logged[-1] == "catch-up: 2 mined, 1 skipped (fresh), 0 remaining"

    # Second run: nothing left to do.
    again = _run(session, root=root, registry_file=registry_file, logged=logged)
    assert again["mined"] == []
    assert again["skipped_registered"] == 3
    assert session.query(Episode).count() == 2


def test_a_rewritten_transcript_is_mined_again_but_the_episode_is_not_duplicated(
    session, root, registry_file, logged
):
    path = _write_session(root, "proj-a", "sess-a", age=timedelta(days=3))
    first = _run(session, root=root, registry_file=registry_file, logged=logged)
    assert len(first["mined"]) == 1
    assert session.query(Episode).count() == 1

    # The session resumed and wrote more (mtime + size change).
    with path.open("a", encoding="utf-8") as fh:
        fh.write(_line("user", "One more thing: also cap the retry count at 5, "
                               "the queue must never spin forever.") + "\n")
    _set_age(path, timedelta(days=1))
    assert not is_registered(load_registry(registry_file), path)

    second = _run(session, root=root, registry_file=registry_file, logged=logged)
    assert [m["path"] for m in second["mined"]] == [str(path)]
    # ``_episode_exists`` is the backstop: still exactly one episode.
    assert session.query(Episode).count() == 1
    entry = load_registry(registry_file)["transcripts"][str(path)]
    assert entry["size"] == path.stat().st_size
    assert entry["turns"] == 7


# ── Bounds: --max and --budget-seconds ──────────────────────────────────


def test_max_one_mines_one_and_reports_the_rest_as_remaining(
    session, root, registry_file, logged
):
    _write_session(root, "proj-a", "sess-a", age=timedelta(days=5))
    _write_session(root, "proj-b", "sess-b", age=timedelta(days=4))
    _write_session(root, "proj-c", "sess-c", age=timedelta(days=3))

    report = _run(session, root=root, registry_file=registry_file,
                  logged=logged, max_files=1)
    assert [Path(m["path"]).stem for m in report["mined"]] == ["sess-a"]
    assert report["remaining"] == 2
    assert logged[-1] == "catch-up: 1 mined, 0 skipped (fresh), 2 remaining"


def test_zero_budget_mines_nothing_and_reports_everything_remaining(
    session, root, registry_file, logged
):
    _write_session(root, "proj-a", "sess-a", age=timedelta(days=5))
    _write_session(root, "proj-b", "sess-b", age=timedelta(days=4))

    report = _run(session, root=root, registry_file=registry_file,
                  logged=logged, budget_seconds=0)
    assert report["mined"] == []
    assert report["remaining"] == 2
    assert report["budget_exhausted"] is True
    assert not registry_file.exists()
    assert session.query(Episode).count() == 0


def test_budget_stops_between_files(session, root, registry_file, logged, monkeypatch):
    """The clock is checked before every file, not only once up front."""
    _write_session(root, "proj-a", "sess-a", age=timedelta(days=5))
    _write_session(root, "proj-b", "sess-b", age=timedelta(days=4))

    real_learn = transcript_mod.learn_from_transcript

    def slow_learn(*args, **kwargs):
        time.sleep(0.05)
        return real_learn(*args, **kwargs)

    monkeypatch.setattr(transcript_mod, "learn_from_transcript", slow_learn)
    report = _run(session, root=root, registry_file=registry_file,
                  logged=logged, budget_seconds=0.02)
    assert len(report["mined"]) == 1
    assert report["remaining"] == 1
    assert report["budget_exhausted"] is True


# ── The live session and the hook-handled one are left alone ────────────


def test_the_live_session_is_skipped(session, root, registry_file, logged, monkeypatch):
    live = _write_session(root, "proj-a", "sess-live", age=timedelta(hours=2))
    other = _write_session(root, "proj-b", "sess-other", age=timedelta(hours=3))
    monkeypatch.setenv("CLAUDE_SESSION_ID", "sess-live")
    monkeypatch.delenv("MEMEE_SESSION", raising=False)

    report = _run(session, root=root, registry_file=registry_file, logged=logged)
    assert [m["path"] for m in report["mined"]] == [str(other)]
    assert report["skipped_live"] == 1
    assert str(live) not in load_registry(registry_file)["transcripts"]


def _patch_db(tmp_path, monkeypatch):
    db_path = tmp_path / "memee-home" / "memee.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    return db_path


def test_transcript_stdin_registers_the_file_so_the_catch_up_skips_it(
    tmp_path, root, monkeypatch
):
    db_path = _patch_db(tmp_path, monkeypatch)
    monkeypatch.setattr(transcript_mod, "default_transcript_root", lambda: root)
    handled = _write_session(root, "proj-a", "sess-hook", age=timedelta(hours=1),
                             now=_real_now())
    missed = _write_session(root, "proj-b", "sess-missed", age=timedelta(hours=1),
                            now=_real_now())

    payload = json.dumps({
        "session_id": "sess-hook",
        "transcript_path": str(handled),
        "cwd": "/work/proj-a",
    })
    result = CliRunner().invoke(cli, ["learn", "--transcript-stdin"], input=payload)
    assert result.exit_code == 0
    assert result.stdout == ""

    registry_file = db_path.parent / "learn-registry.json"
    reg = load_registry(registry_file)["transcripts"]
    assert str(handled) in reg
    assert reg[str(handled)]["session_id"] == "sess-hook"

    result = CliRunner().invoke(cli, ["learn", "--catch-up", "--dry-run"])
    assert result.exit_code == 0
    # ``.stdout``, not ``.output``: a fresh DB logs its alembic migration to
    # stderr and Click's ``output`` interleaves both streams.
    assert result.stdout.splitlines()[0].startswith(
        "1 transcript to mine (oldest 1 h) · 0 fresh skipped · registry 1 files"
    )
    assert f"{missed.name}  1 h  6 turns" in result.stdout
    assert f"{handled.name}  1 h  skipped: registered" in result.stdout


def test_explicit_transcript_flag_registers_the_file_too(tmp_path, root, monkeypatch):
    db_path = _patch_db(tmp_path, monkeypatch)
    path = _write_session(root, "proj-a", "sess-flag", age=timedelta(hours=1),
                          now=_real_now())
    result = CliRunner().invoke(cli, ["learn", "--transcript", str(path)])
    assert result.exit_code == 0
    reg = load_registry(db_path.parent / "learn-registry.json")["transcripts"]
    assert is_registered({"transcripts": reg}, path)


# ── --dry-run writes nothing ────────────────────────────────────────────


def test_dry_run_writes_nothing(session, root, registry_file, logged):
    _write_session(root, "proj-a", "sess-a", age=timedelta(days=6))
    _write_session(root, "proj-b", "sess-b", age=timedelta(minutes=1))

    report = _run(session, root=root, registry_file=registry_file,
                  logged=logged, dry_run=True)
    assert len(report["mined"]) == 1
    assert report["mined"][0]["turns"] == 6
    assert report["skipped_fresh"] == 1
    assert not registry_file.exists()
    assert session.query(Memory).count() == 0
    assert session.query(Episode).count() == 0
    assert session.query(ContextBlob).count() == 0
    assert logged == []

    from memee.engine.transcript import format_catch_up_plan

    text = format_catch_up_plan(report)
    assert text.splitlines()[0] == (
        "1 transcript to mine (oldest 6 d) · 1 fresh skipped · registry 0 files"
    )
    assert "sess-a.jsonl  6 d  6 turns" in text
    assert "sess-b.jsonl  1 min  skipped: fresh" in text


def test_cli_dry_run_is_the_only_mode_that_prints_to_stdout(
    tmp_path, root, monkeypatch
):
    _patch_db(tmp_path, monkeypatch)
    monkeypatch.setattr(transcript_mod, "default_transcript_root", lambda: root)
    _write_session(root, "proj-a", "sess-a", age=timedelta(days=6), now=_real_now())

    dry = CliRunner().invoke(cli, ["learn", "--catch-up", "--dry-run"])
    assert dry.exit_code == 0
    assert dry.stdout.startswith("1 transcript to mine (oldest 6 d)")

    live = CliRunner().invoke(cli, ["learn", "--catch-up"])
    assert live.exit_code == 0
    assert live.stdout == ""
    assert "catch-up: 1 mined" in live.stderr

    from memee.cli import _learn_log_path

    log = _learn_log_path().read_text()
    assert "catch-up sess-a.jsonl: memee learn: transcript 6 turns" in log
    assert "catch-up: 1 mined, 0 skipped (fresh), 0 remaining" in log

    # A second start finds nothing and stays completely silent.
    quiet = CliRunner().invoke(cli, ["learn", "--catch-up"])
    assert quiet.exit_code == 0
    assert quiet.stdout == ""
    assert "catch-up" not in quiet.stderr


# ── Discovery mirrors the claude-code import adapter ────────────────────


def test_discovery_skips_subagent_and_nested_files(root):
    top = _write_session(root, "proj-a", "sess-a", age=timedelta(days=1))
    (root / "proj-a" / "agent-xyz.jsonl").write_text("{}\n")
    nested = root / "proj-a" / "sess-a" / "subagents"
    nested.mkdir(parents=True)
    (nested / "agent-1.jsonl").write_text("{}\n")
    (root / "proj-a" / "notes.txt").write_text("x")
    assert discover_transcripts(root) == [top]
    assert discover_transcripts(root / "does-not-exist") == []


# ── Failure isolation ───────────────────────────────────────────────────


def test_an_exception_in_one_file_is_logged_and_the_loop_continues(
    session, root, registry_file, logged, monkeypatch
):
    bad = _write_session(root, "proj-a", "sess-bad", age=timedelta(days=5))
    good = _write_session(root, "proj-b", "sess-good", age=timedelta(days=4))

    real_learn = transcript_mod.learn_from_transcript

    def flaky(db, path, **kwargs):
        if Path(path) == bad:
            raise RuntimeError("disk on fire")
        return real_learn(db, path, **kwargs)

    monkeypatch.setattr(transcript_mod, "learn_from_transcript", flaky)
    report = _run(session, root=root, registry_file=registry_file, logged=logged)

    assert [m["path"] for m in report["mined"]] == [str(good)]
    assert [e["path"] for e in report["errors"]] == [str(bad)]
    assert any("sess-bad.jsonl: RuntimeError: disk on fire" in ln for ln in logged)
    assert logged[-1] == "catch-up: 1 mined, 1 failed, 0 skipped (fresh), 0 remaining"
    reg = load_registry(registry_file)["transcripts"]
    # The failed file is NOT registered — it gets another chance next run.
    assert str(bad) not in reg and str(good) in reg


def test_cli_catch_up_exits_zero_when_everything_is_broken(tmp_path, root, monkeypatch):
    _patch_db(tmp_path, monkeypatch)

    def boom(*args, **kwargs):
        raise RuntimeError("no engine today")

    monkeypatch.setattr(transcript_mod, "catch_up", boom)
    result = CliRunner().invoke(cli, ["learn", "--catch-up"])
    assert result.exit_code == 0
    assert result.stdout == ""

    from memee.cli import _learn_log_path

    assert "catch-up: RuntimeError: no engine today" in _learn_log_path().read_text()


def test_a_corrupt_registry_reads_as_empty(tmp_path):
    p = tmp_path / "learn-registry.json"
    p.write_text("{not json")
    assert load_registry(p) == {"version": 1, "transcripts": {}}
    p.write_text(json.dumps({"transcripts": []}))
    assert load_registry(p)["transcripts"] == {}


# ── Hook wiring ─────────────────────────────────────────────────────────


def _memee_session_start_commands(cfg: dict) -> list[str]:
    from memee.hooks_config import MEMEE_MARK

    return [
        e["command"]
        for block in cfg["hooks"]["SessionStart"]
        for e in block.get("hooks", [])
        if e.get(MEMEE_MARK) is True
    ]


def test_hook_definitions_carry_two_session_start_entries():
    import shlex

    from memee.hooks_config import MEMEE_MARK, memee_hook_definitions

    entries = memee_hook_definitions()["SessionStart"]
    assert len(entries) == 2
    brief, catch = entries
    first = shlex.split(brief["command"])
    assert first[1] == "brief" or first[0].endswith("memee-hook-brief")
    assert brief[MEMEE_MARK] is True
    parts = shlex.split(catch["command"])
    assert os.path.basename(parts[0]).replace(".exe", "") == "memee"
    assert parts[1:] == ["learn", "--catch-up"]
    assert catch["timeout"] == 15
    assert catch[MEMEE_MARK] is True


def test_merge_twice_keeps_exactly_two_and_a_foreign_hook(tmp_path):
    from memee.hooks_config import (
        install_hooks_for_tool,
        merge_hooks,
        read_settings,
    )

    cfg = {"hooks": {"SessionStart": [
        {"matcher": "", "hooks": [{"type": "command", "command": "my-own-start.sh"}]},
    ]}}
    cfg = merge_hooks(merge_hooks(merge_hooks(cfg)))
    cmds = _memee_session_start_commands(cfg)
    assert len(cmds) == 2
    assert sum("learn --catch-up" in c for c in cmds) == 1
    assert sum(" brief " in c or "memee-hook-brief " in c for c in cmds) == 1
    all_cmds = [
        e["command"]
        for block in cfg["hooks"]["SessionStart"]
        for e in block.get("hooks", [])
    ]
    assert all_cmds.count("my-own-start.sh") == 1

    # The same through the file-level installer doctor --fix-hooks uses.
    path = tmp_path / "settings.json"
    for _ in range(3):
        install_hooks_for_tool(path, backup=False)
    on_disk, _ = read_settings(path)
    assert len(_memee_session_start_commands(on_disk)) == 2
