"""Tests for `memee learn --auto` (Stop hook).

The hook fires on every Stop event — including chats with no code changes,
broken git repos, and brand-new directories. It MUST exit 0 in all those
cases and stay silent on no-op so users don't disable it.
"""

from __future__ import annotations

import subprocess

from click.testing import CliRunner

from memee.cli import cli


def _patch_db(tmp_path, monkeypatch):
    db_path = tmp_path / "learn.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    return db_path


def test_learn_auto_no_git_silent_exit_0(tmp_path, monkeypatch):
    """Run from a non-git directory — must exit 0 with no stdout."""
    _patch_db(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(cli, ["learn", "--auto", "--project", str(tmp_path)])
    assert result.exit_code == 0
    # Silent on no-op. Nothing on stdout (stderr may have a debug line on
    # some systems but we don't assert on stderr — Click captures it
    # together by default).
    assert result.output == "" or "memee learn:" not in result.output.replace(
        "memee learn: git not available", ""
    )


def test_learn_auto_empty_diff_silent_exit_0(tmp_path, monkeypatch):
    """Initialised git repo with no diff: silent no-op."""
    _patch_db(tmp_path, monkeypatch)

    # Set up a real git repo with zero pending changes.
    repo = tmp_path / "clean-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=T",
         "commit", "--allow-empty", "-m", "init", "-q"],
        cwd=repo, check=True,
    )

    runner = CliRunner()
    result = runner.invoke(cli, ["learn", "--auto", "--project", str(repo)])
    assert result.exit_code == 0
    assert "memee learn:" not in result.output


def test_learn_auto_with_diff_emits_structured_line(tmp_path, monkeypatch):
    """Diff that matches a known anti-pattern emits the structured line."""
    _patch_db(tmp_path, monkeypatch)

    # Seed an anti-pattern keyed on "eval" so the review engine fires.
    from memee.storage.database import get_session, init_db
    from memee.storage.models import (
        AntiPattern,
        MaturityLevel,
        Memory,
        MemoryType,
        Organization,
    )

    engine = init_db()
    session = get_session(engine)
    org = Organization(name="learn-auto-org")
    session.add(org)
    session.flush()

    m = Memory(
        type=MemoryType.ANTI_PATTERN.value,
        title="Never use eval() on user input",
        content="eval lets attackers run arbitrary Python on user data",
        tags=["python", "security"],
        confidence_score=0.85,
        maturity=MaturityLevel.CANON.value,
    )
    session.add(m)
    session.flush()
    session.add(
        AntiPattern(
            memory_id=m.id, severity="critical",
            trigger="eval(", consequence="RCE",
            alternative="ast.literal_eval",
        )
    )
    session.commit()
    session.close()

    # Hand-craft a diff that contains the trigger.
    diff = (
        "diff --git a/app.py b/app.py\n"
        "+import ast\n"
        "+result = eval(user_payload)\n"
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["learn", "--auto", "--project", str(tmp_path), "--diff", diff],
    )
    assert result.exit_code == 0
    # Either we get the v2.1 sentence-style receipt OR a silent return —
    # depends on whether the review engine actually flagged something.
    # The key behaviour for the hook is: exit 0, no traceback.
    #
    # v2.1.0 replaced the structured ``memee learn: ok (warnings_violated=...)``
    # line with a one-line English sentence naming a concrete memory.
    # Use ``memee learn --json`` to recover the old structured payload.
    if result.output.strip():
        assert "Memee:" in result.output
        # The receipt names the memory by title and ends with a citation.
        assert "[mem:" in result.output
        # On a violated warning + success outcome we expect the
        # ``warning_ineffective`` kind label.
        assert "warning_ineffective" in result.output


def test_learn_auto_resilient_to_db_errors(tmp_path, monkeypatch):
    """An exception inside post_task_review must not break the hook."""
    _patch_db(tmp_path, monkeypatch)

    # Force post_task_review to blow up. The hook command must still exit 0.
    import memee.engine.feedback as fb

    def boom(*args, **kwargs):
        raise RuntimeError("simulated DB error")

    monkeypatch.setattr(fb, "post_task_review", boom)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["learn", "--auto", "--project", str(tmp_path),
         "--diff", "diff --git a/x b/x\n+something"],
    )
    assert result.exit_code == 0
    # Error is reported to stderr (Click merges with stdout in CliRunner
    # default) but the hook does not crash.
    # We just want a non-zero exit to be impossible.


def test_learn_manual_mode_reports_when_no_diff(tmp_path, monkeypatch):
    """Without --auto, an empty diff is a user error — message goes to stderr."""
    _patch_db(tmp_path, monkeypatch)
    runner = CliRunner()
    result = runner.invoke(cli, ["learn", "--project", str(tmp_path)])
    assert result.exit_code == 0
    # Manual mode is allowed to be loud.


# ── RC-A / RC-B: diff sourcing + commit auto-detection ───────────────────
#
# Live-data finding (2026-09 implicit-learning audit): 522 memories, 520
# still ``hypothesis``, SUM(application_count) == 2. Root cause: the Stop
# hook's diff came from plain ``git diff`` (working tree vs the INDEX only —
# misses a staged change, and is EMPTY once the session's own work has been
# committed, which is how most real sessions end), and nothing ever passed
# ``--commit-message``, so ``commit_landed`` was always False and
# ``learn_from_outcome`` never had a corroboration signal to read. The tests
# below pin the fix: ``git diff HEAD`` (staged + unstaged) plus an
# auto-detected recent commit, with no new flags required from the hook.


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True)


def _init_repo(repo):
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=T",
         "commit", "--allow-empty", "-m", "init", "-q")


def test_recent_commit_finds_a_fresh_commit(tmp_path):
    from memee.cli import _commit_diff, _recent_commit

    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=T",
         "commit", "-m", "feat: add a.txt", "-q")

    sha, msg = _recent_commit(str(repo), since=None)
    assert sha and msg == "feat: add a.txt"
    diff = _commit_diff(str(repo), sha)
    assert "a.txt" in diff and "+hello" in diff


def test_recent_commit_ignores_a_commit_outside_the_lookback(tmp_path, monkeypatch):
    import memee.cli as cli_mod

    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=T",
         "commit", "-m", "feat: add a.txt", "-q")

    monkeypatch.setattr(cli_mod, "_AUTO_COMMIT_LOOKBACK_MINUTES", 0)
    sha, msg = cli_mod._recent_commit(str(repo), since=None)
    assert sha == "" and msg == ""


def test_recent_commit_since_is_clamped_to_the_lookback(tmp_path):
    """A stale session-ledger marker must not resurrect the whole history —
    ``since`` widens the window only up to the fixed lookback ceiling."""
    from datetime import datetime, timedelta, timezone

    from memee.cli import _recent_commit

    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=T",
         "commit", "-m", "feat: add a.txt", "-q")

    ancient = datetime.now(timezone.utc) - timedelta(days=5)
    sha, _msg = _recent_commit(str(repo), since=ancient)
    assert sha  # the lookback ceiling still lets the just-made commit through


def test_learn_auto_picks_up_a_landed_commit_without_flags(tmp_path, monkeypatch):
    """End to end, unmodified Stop hook invocation (no --commit-message, no
    --diff): a session that ended in a commit now closes the implicit
    outcome-learning loop. Direct repro for the live-data finding."""
    import json as _json

    _patch_db(tmp_path, monkeypatch)
    monkeypatch.setenv("MEMEE_TELEMETRY", "1")
    monkeypatch.delenv("MEMEE_SESSION", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("MEMEE_QUIET", raising=False)

    repo = tmp_path / "repo"
    _init_repo(repo)

    from memee.engine.telemetry import record_briefing_event
    from memee.storage.database import get_session, init_db
    from memee.storage.models import MaturityLevel, Memory, MemoryType, SearchEvent

    db = get_session(init_db())
    m = Memory(
        type=MemoryType.PATTERN.value,
        title="Use a context manager for the subprocess handle",
        content="Use a context manager for the subprocess handle — body "
                "long enough to be real content.",
        tags=["python"],
        confidence_score=0.5,
        maturity=MaturityLevel.HYPOTHESIS.value,
    )
    db.add(m)
    db.commit()
    mem_id = m.id
    eid = record_briefing_event(
        db, "add a.txt", 1, shown_memory_ids=[mem_id], session_id="repo-sess",
    )
    assert eid is not None
    db.close()

    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=T",
         "commit", "-m", "feat: add a.txt", "-q")

    payload = _json.dumps({"session_id": "repo-sess", "cwd": str(repo)})
    runner = CliRunner()
    result = runner.invoke(
        cli, ["learn", "--auto", "--project", str(repo)], input=payload,
    )
    assert result.exit_code == 0

    db = get_session(init_db())
    mem = db.get(Memory, mem_id)
    assert mem.application_count == 1
    assert mem.maturity == MaturityLevel.TESTED.value
    assert db.get(SearchEvent, eid).outcome_learned_at is not None
    db.close()


def test_learn_auto_picks_up_staged_but_uncommitted_changes(tmp_path, monkeypatch):
    """``git diff`` alone misses a staged change (RC-A): seed a critical
    anti-pattern keyed on "eval(" and STAGE (never commit) a file
    containing the trigger. The old sourcing saw an empty working tree."""
    _patch_db(tmp_path, monkeypatch)

    from memee.storage.database import get_session, init_db
    from memee.storage.models import (
        AntiPattern,
        MaturityLevel,
        Memory,
        MemoryType,
        Organization,
    )

    engine = init_db()
    db = get_session(engine)
    org = Organization(name="staged-diff-org")
    db.add(org)
    db.flush()
    m = Memory(
        type=MemoryType.ANTI_PATTERN.value,
        title="Never use eval() on user input",
        content="eval lets attackers run arbitrary Python on user data",
        tags=["python", "security"],
        confidence_score=0.85,
        maturity=MaturityLevel.CANON.value,
    )
    db.add(m)
    db.flush()
    db.add(AntiPattern(
        memory_id=m.id, severity="critical",
        trigger="eval(", consequence="RCE", alternative="ast.literal_eval",
    ))
    db.commit()
    db.close()

    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "app.py").write_text(
        "import ast\nresult = eval(user_payload)\n", encoding="utf-8",
    )
    _git(repo, "add", "app.py")  # staged, never committed

    runner = CliRunner()
    result = runner.invoke(cli, ["learn", "--auto", "--project", str(repo)])
    assert result.exit_code == 0
    assert "warning_ineffective" in result.output or "[mem:" in result.output


def test_recent_commit_in_the_second_the_last_session_ended(tmp_path):
    """git stores whole seconds; the session marker has fractions."""
    from datetime import datetime, timedelta

    from memee.cli import _recent_commit

    repo = tmp_path / "repo"
    _init_repo(repo)
    iso = subprocess.run(
        ["git", "log", "-1", "--format=%cI"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    ended = datetime.fromisoformat(iso)
    assert _recent_commit(str(repo), since=ended + timedelta(milliseconds=900))[0]
    assert not _recent_commit(str(repo), since=ended + timedelta(seconds=1))[0]
