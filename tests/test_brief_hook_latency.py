"""Per-prompt hook latency (audit 2026-11-14, item 5).

* a chit-chat prompt leaves ``memee brief`` before SQLAlchemy is imported
  and prints nothing;
* a hook run opens the DB once, and skips create_all + the bootstraps when
  the schema stamp (``PRAGMA user_version``) is current;
* ``seen_refs`` has an index on ``search_events(session_id, created_at)``;
* the brief hooks carry a ``timeout``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import text

import memee
from memee import cli as cli_mod
from memee import config
from memee.engine.brief_terms import hook_prompt_is_silent

_SRC = str(Path(memee.__file__).resolve().parents[1])

_PROBE = (
    "import sys, atexit\n"
    "atexit.register(lambda: sys.stderr.write("
    "'\\nSQLA=%s\\n' % ('sqlalchemy' in sys.modules)))\n"
    "sys.argv = ['memee', 'brief', '--format', 'compact', '--budget', '200',"
    " '--fast', '--project', sys.argv[1]]\n"
    "from memee.cli import main\n"
    "main()\n"
)


def _run_hook(tmp_path, prompt: str, **env_extra) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("MEMEE_QUIET", None)
    env.update(
        PYTHONPATH=_SRC + os.pathsep + env.get("PYTHONPATH", ""),
        MEMEE_DB_PATH=str(tmp_path / "hook.db"),
        MEMEE_HOME=str(tmp_path / "memee-home"),
        HOME=str(tmp_path),
        **env_extra,
    )
    payload = json.dumps({"hook_event_name": "UserPromptSubmit",
                          "session_id": "lat-1", "cwd": str(tmp_path),
                          "prompt": prompt})
    return subprocess.run(
        [sys.executable, "-c", _PROBE, str(tmp_path)],
        input=payload, capture_output=True, text=True, env=env, timeout=120,
    )


class TestChitChatEarlyExit:
    @pytest.mark.parametrize("prompt", ["ok díky", "stav?", "pokračuj", "napiš test"])
    def test_no_sqlalchemy_no_output(self, tmp_path, prompt):
        proc = _run_hook(tmp_path, prompt)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == ""
        assert "SQLA=False" in proc.stderr
        assert not (tmp_path / "hook.db").exists()

    def test_real_prompt_still_opens_the_db(self, tmp_path):
        proc = _run_hook(tmp_path, "postgres connection pooling timeout")
        assert proc.returncode == 0, proc.stderr
        assert "SQLA=True" in proc.stderr

    def test_gate_kill_switch_disables_the_exit(self, tmp_path):
        proc = _run_hook(tmp_path, "ok díky", MEMEE_BRIEF_PROMPT_GATE="0")
        assert "SQLA=True" in proc.stderr

    def test_silence_rule(self, monkeypatch):
        for v in ("MEMEE_BRIEF_PROMPT_GATE", "MEMEE_BRIEF_PROMPT_MIN_TERMS",
                  "MEMEE_BRIEF_MIN_SCORE"):
            monkeypatch.delenv(v, raising=False)
        assert hook_prompt_is_silent("ok díky")
        assert hook_prompt_is_silent("test")
        assert not hook_prompt_is_silent("")  # SessionStart still briefs
        assert not hook_prompt_is_silent("router gate review")
        # Counted over the whole text: terms past the router's char cap still
        # keep the early exit off (the router decides on the capped text).
        assert not hook_prompt_is_silent("ok " * 400 + "router gate")
        monkeypatch.setenv("MEMEE_BRIEF_PROMPT_MIN_TERMS", "1")
        assert not hook_prompt_is_silent("test")


class TestSingleFastOpen:
    def _invoke(self, monkeypatch, tmp_path, prompt="postgres connection pooling"):
        import memee.storage.database as database

        monkeypatch.setattr(config.settings, "db_path", tmp_path / "once.db")
        monkeypatch.delenv("MEMEE_QUIET", raising=False)
        # The weekly digest opens its own (fast) engine once per 7 days;
        # this test is about brief's own open.
        monkeypatch.setenv("MEMEE_NO_DIGEST", "1")
        calls = {"init_db": 0, "fast": 0}
        real_init, real_fast = database.init_db, database.init_db_fast

        def counting_init(*a, **kw):
            calls["init_db"] += 1
            return real_init(*a, **kw)

        def counting_fast(*a, **kw):
            calls["fast"] += 1
            # the real fast path; a full init it falls back to is counted above
            return real_fast(*a, **kw)

        monkeypatch.setattr(database, "init_db", counting_init)
        monkeypatch.setattr(database, "init_db_fast", counting_fast)
        payload = {"prompt": prompt, "session_id": "s-1", "cwd": str(tmp_path),
                   "hook_event_name": "UserPromptSubmit"}
        result = CliRunner().invoke(
            cli_mod.cli,
            ["brief", "--project", str(tmp_path), "--format", "compact",
             "--budget", "200", "--fast"],
            input=json.dumps(payload),
        )
        assert result.exit_code == 0, result.output
        return calls

    def test_hook_opens_once_and_skips_bootstrap_when_current(self, monkeypatch, tmp_path):
        from memee.storage.database import get_engine, init_db

        init_db(get_engine(tmp_path / "once.db"))  # stamps user_version
        calls = self._invoke(monkeypatch, tmp_path)
        assert calls == {"init_db": 0, "fast": 1}

    def test_unstamped_db_gets_one_full_init(self, monkeypatch, tmp_path):
        calls = self._invoke(monkeypatch, tmp_path)
        assert calls == {"init_db": 1, "fast": 1}

    def test_chitchat_opens_nothing(self, monkeypatch, tmp_path):
        calls = self._invoke(monkeypatch, tmp_path, prompt="ok díky")
        assert calls == {"init_db": 0, "fast": 0}


class TestSchemaStamp:
    def test_init_db_writes_the_stamp(self, tmp_path):
        from memee.storage.database import get_engine, init_db, schema_stamp

        engine = init_db(get_engine(tmp_path / "s.db"))
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA user_version").scalar() == schema_stamp()

    def test_stale_stamp_runs_the_bootstrap(self, tmp_path, monkeypatch):
        import memee.storage.database as database

        engine = database.init_db(database.get_engine(tmp_path / "s.db"))
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA user_version = 7")
            conn.commit()
        ran = []
        monkeypatch.setattr(database, "init_db", lambda e=None: ran.append(e) or e)
        database.init_db_fast(engine)
        assert ran == [engine]

    def test_stamp_tracks_the_metadata(self, monkeypatch):
        import memee.storage.database as database

        before = database.schema_stamp()
        monkeypatch.setattr(database, "_BOOTSTRAP_REV", database._BOOTSTRAP_REV + 1)
        assert database.schema_stamp() != before


class TestSessionIndex:
    _SEEN_SQL = (
        "SELECT bb.layer, bb.ref FROM briefing_bullets bb "
        "JOIN search_events se ON se.id = bb.event_id "
        "WHERE se.ranker_version = 'briefing' AND se.session_id = 's' "
        "AND se.created_at >= '2026-01-01' AND bb.layer != 'L0'"
    )

    def _plan(self, engine) -> str:
        with engine.connect() as conn:
            rows = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + self._SEEN_SQL).fetchall()
        return " ".join(str(r[-1]) for r in rows)

    def test_seen_refs_uses_the_session_index(self, db_engine):
        assert "ix_search_events_session_created" in self._plan(db_engine)

    def test_legacy_db_gets_the_index_from_bootstrap(self, db_engine):
        from memee.storage.database import init_db

        with db_engine.connect() as conn:
            conn.execute(text("DROP INDEX ix_search_events_session_created"))
            conn.exec_driver_sql("PRAGMA user_version = 0")
            conn.commit()
        assert "ix_search_events_session_created" not in self._plan(db_engine)
        init_db(db_engine)
        assert "ix_search_events_session_created" in self._plan(db_engine)


def test_brief_hooks_have_a_timeout():
    from memee.hooks_config import memee_hook_definitions

    defs = memee_hook_definitions()
    briefs = [
        e for event in ("SessionStart", "UserPromptSubmit") for e in defs[event]
        if " brief " in e["command"] or "memee-hook-brief " in e["command"]
    ]
    assert len(briefs) == 2
    assert all(isinstance(e.get("timeout"), int) and e["timeout"] > 0 for e in briefs)
