"""What the trial of January 2027 found in the part everybody uses."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from memee.cli import _to_compact, cli
from memee.engine.quality_gate import run_quality_gate
from memee.engine.search import search_anti_patterns
from memee.storage.models import AntiPattern, Memory, Project
from memee.storage.projects import repo_key


def test_a_line_that_ends_with_a_mark_in_brackets_is_no_footer():
    raw = ("Warnings:\n- ⚠ Never deploy on Friday [mem:12345678] [from Sam, team]\n"
           "- Cache prices [⚠ conflicts with existing canon]\n\n[12 memories available]\n"
           "[~300 tokens, search for more]")
    out = _to_compact(raw, 500, lambda s: len(s) // 4, with_footer=False)
    assert "Friday" in out and "Cache prices" in out
    assert "12 memories" not in out and "300 tokens" not in out


def test_always_and_never_are_two_notes(session):
    body = "Prices change every hour, so the age of what is shown matters to buyers."
    session.add(Memory(type="lesson", title="Always use the cache for prices", content=body,
                       tags=["prices"]))
    session.commit()
    again = run_quality_gate(session, "Never use the cache for prices", body, ["prices"], "lesson")
    same = run_quality_gate(session, "Use the cache for prices", body, ["prices"], "lesson")
    assert not again.merged and same.merged


def test_a_retired_warning_does_not_stop_anyone(session):
    for title, maturity in (("Deploying on Friday breaks billing", "deprecated"),
                            ("Deploying on Monday breaks billing", "tested")):
        m = Memory(type="anti_pattern", title=title, content="Nobody is there to fix the deploy.",
                   maturity=maturity)
        session.add(m)
        session.flush()
        session.add(AntiPattern(memory_id=m.id, severity="high", trigger="deploy", consequence="c"))
    session.commit()
    found = [r["memory"].title for r in search_anti_patterns(session, "deploying breaks billing")]
    assert found == ["Deploying on Monday breaks billing"]


@pytest.mark.parametrize("url", [
    "git@github.com:Acme/Web.git", "https://github.com/acme/web", "ssh://git@github.com/acme/web.git",
    "https://someone:secret@github.com/acme/web.git/",
])
def test_one_repository_has_one_key(tmp_path, url):
    def key(name, origin):
        d = tmp_path / name / ".git"
        d.mkdir(parents=True)
        (d / "config").write_text(f'[remote "origin"]\n\turl = {origin}\n')
        return repo_key(str(d.parent))
    assert key("a", url) == key("b", "https://github.com/acme/web.git")
    assert key("c", "https://github.com/acme/web2") != key("d", url)
    assert not repo_key(str(tmp_path))


def test_a_warning_can_belong_to_a_project(tmp_path, monkeypatch):
    from sqlalchemy import create_engine

    from memee.storage.database import get_session, init_db

    engine = init_db(create_engine(f"sqlite:///{tmp_path}/m.db"))
    monkeypatch.setattr("memee.storage.database.init_db", lambda *a: engine)
    shop = tmp_path / "work" / "shop"
    (shop / ".git").mkdir(parents=True)
    monkeypatch.setattr("memee.engine.behavioral._is_scratch", lambda p: False)
    r = CliRunner().invoke(cli, ["warn", "Never restart the queue by hand", "--trigger", "stuck jobs",
                                  "--consequence", "jobs run twice", "--project", str(shop)])
    assert r.exit_code == 0, r.output
    with get_session(engine) as s:
        assert [p.project.name for p in s.query(Memory).one().projects] == ["shop"]
        assert s.query(Project).count() == 1
