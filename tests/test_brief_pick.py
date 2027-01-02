"""Choosing the notes of a task briefing: model, rule, and the eval."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from memee.engine import brief_pick, briefing_eval
from memee.engine.router import smart_briefing
from memee.storage.models import AntiPattern, Memory, Project, ProjectMemory

TASK = "deploy the payment webhook"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in ("MEMEE_BRIEF_SELECT", "MEMEE_BRIEF_TOKEN_BUDGET"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(brief_pick, "_resting", {})
    monkeypatch.setattr(brief_pick, "endpoints", lambda: [])


@pytest.fixture
def shop(session, org):
    home, other = (Project(organization_id=org.id, name=n, path=f"/work/{n}")
                   for n in ("Shop", "Other"))
    session.add_all([home, other])
    session.flush()
    words = "amber basil cedar delta quartz fjord grove heron".split()
    # Near-identical titles would be collapsed, so each is its own sentence.
    warnings = ["anti_pattern: skipping signature checks", "anti_pattern: logging card numbers",
                "anti_pattern: retrying without a key", "anti_pattern: editing live config",
                "anti_pattern: hardcoded hostnames", "anti_pattern: silent timeouts"]
    decisions = ["Queue events in Postgres", "Stripe stays the only provider", "Two workers per zone",
                 "Refunds need a human", "Keep raw bodies thirty days", "Ship on Tuesdays"]
    titles = {("decision", i): t for i, t in enumerate(decisions)}
    titles |= {("anti_pattern", i): t for i, t in enumerate(warnings)}

    def add(kind, i, project):
        m = Memory(type=kind, title=titles.get((kind, i), f"{words[i]} {kind} learned late"),
                   content=f"{words[i]} detail for the payment webhook deploy", tags=[words[i]])
        session.add(m)
        session.flush()
        if kind == "anti_pattern":
            session.add(AntiPattern(memory_id=m.id, severity="low", trigger="t", consequence="c"))
        if project is not None:
            session.add(ProjectMemory(project_id=project.id, memory_id=m.id))
        return m

    notes = [add(k, i, home) for i in range(6) for k in ("decision", "anti_pattern")]
    notes += [add("lesson", 6, home), add("lesson", 7, other)]
    session.commit()
    return {"home": home, "notes": notes}


def _shown(text):
    return [ln for ln in text.splitlines() if "[mem:" in ln]


def test_rule_mixes_warnings_and_others(session, shop):
    lines = _shown(smart_briefing(session, "/work/Shop", task=TASK))
    assert sum("anti_pattern" in ln for ln in lines) == 4
    assert len(lines) == 8


def test_model_chooses_and_foreign_lessons_are_not_offered(session, shop, monkeypatch):
    offered = []

    def ask(task, project, memories):
        offered.extend(memories)
        assert (task, project) == (TASK, "Shop")
        return [i for i, m in enumerate(memories) if m.type == "lesson"]

    monkeypatch.setattr(brief_pick, "ask_model", ask)
    lines = _shown(smart_briefing(session, "/work/Shop", task=TASK))
    assert len(lines) == 1 and "grove lesson" in lines[0]
    assert not any("heron" in m.title for m in offered)
    monkeypatch.setattr(brief_pick, "ask_model", lambda *a: [])
    assert not _shown(smart_briefing(session, "/work/Shop", task=TASK))


def test_hook_prompts_and_empty_tasks_never_ask_a_model(session, shop, monkeypatch):
    def boom(*a):
        raise AssertionError("asked a model")

    monkeypatch.setattr(brief_pick, "ask_model", boom)
    smart_briefing(session, "/work/Shop", task="")
    smart_briefing(session, "/work/Shop", task=TASK, per_prompt=True)
    smart_briefing(session, "/work/Shop", task=TASK, per_prompt=True, select="rule")


def test_dead_server_is_skipped_then_left_alone(shop, monkeypatch):
    from memee.engine import llm_extract

    calls = []

    def chat(messages, *, base_url, **k):
        calls.append(base_url)
        if "dead" in base_url:
            raise llm_extract.LLMError("down")
        return "<think>[9]</think> [2, 0, 2, 99]"

    monkeypatch.setattr(llm_extract, "chat_completion", chat)
    monkeypatch.setattr(brief_pick, "endpoints", lambda: [
        (llm_extract.Endpoint(f"http://{h}/v1", "m"), 1.0) for h in ("dead", "live")])
    for _ in range(2):
        assert brief_pick.ask_model(TASK, "Shop", shop["notes"]) == [2, 0]
    assert calls == ["http://dead/v1", "http://live/v1", "http://live/v1"]


def test_unreadable_reply_is_no_answer():
    assert brief_pick.parse("I would take note 3", 5) is None
    assert brief_pick.parse("[]", 5) == []
    assert brief_pick.parse("[77]", 5) is None
    assert brief_pick.parse('["3", "0"]', 5) == [3, 0]
    assert brief_pick.parse('Sure: [{"note": 2, "reason": "see [mem:1]"}, {"n": "1"}]', 5) == [2, 1]
    assert brief_pick.parse(str(list(range(20))), 20) == list(range(8))


def test_get_briefing_does_not_block_the_server(session, shop, monkeypatch):
    from memee import mcp_server

    monkeypatch.setattr(mcp_server, "_get_session", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)
    threads = []
    monkeypatch.setattr(brief_pick, "ask_model",
                        lambda *a: threads.append(threading.current_thread()) or [0])
    text = asyncio.run(mcp_server.get_briefing(project_path="/work/Shop", task=TASK))
    assert len(_shown(text)) == 1
    assert threads and threads[0] is not threading.main_thread()


def test_eval_compares_the_ways(session, shop, tmp_path, monkeypatch):
    call = {"cwd": "/work/Shop", "message": {"content": [
        {"type": "tool_use", "name": "mcp__memee__get_briefing", "input": {"task": TASK}}]}}
    log = tmp_path / "p" / "s.jsonl"
    log.parent.mkdir()
    log.write_text(json.dumps(call) + "\nnot json get_briefing \"tool_use\"\n")
    tasks = briefing_eval.collect_tasks(tmp_path)
    assert tasks == [{"task": TASK, "project": "/work/Shop"}]

    def judge(messages, **k):
        notes = messages[1]["content"].split("NOTE ")[1:]
        return json.dumps({str(i): 2 if "[anti_pattern]" in n else 0
                           for i, n in enumerate(notes)})

    monkeypatch.setattr("memee.engine.session_llm.call_llm", judge)
    rows = briefing_eval.replay(session.get_bind(), tasks, ["off", "rule"], sample=5, seed=1)
    assert briefing_eval.judge(rows, None) == []
    got = briefing_eval.report(rows, ["off", "rule"])
    assert got["rule"] == {"tasks": 1, "shown": 8.0, "useful": 4.0, "off_topic": 0.5,
                           "helped": 1, "unjudged": 0}

    def down(messages, **k):
        raise RuntimeError("server is away")

    monkeypatch.setattr("memee.engine.session_llm.call_llm", down)
    assert "server is away" in briefing_eval.judge(rows, None)[0]
    assert not rows[0]["scores"]


@pytest.mark.parametrize("text", [
    "Chose on 2026-12-14, applies from 2026-12-14 08:30:05+00:00", "Dne 14. 12. 2026 a 3.10.2026",
    "server 100.64.0.1 and 192.168.0.34:8080", "measure 300 Hz-4 kHz, 120-380 Hz, 1024 768",
    "queue 1798094917-51be310f", "clone git@github.com:o/r.git, icon@2x.png",
])
def test_dates_and_addresses_are_not_contacts(text):
    from memee.redaction import classify_sensitivity, redact_pii

    assert classify_sensitivity(text) == "internal"
    assert redact_pii(text) == text


@pytest.mark.parametrize("contact", [
    "+420 777 123 456", "777 123 456", "(212) 555-0147", "+14155550123", "02 1234 5678",
    "jana.novakova@firma.cz", "777-123-456",
])
def test_contacts_are_still_found(contact):
    from memee.redaction import classify_sensitivity, redact_pii

    text = f"Od 2026-12-14 volat {contact}, prosim"
    assert classify_sensitivity(text) == "confidential"
    assert contact not in redact_pii(text) and "2026-12-14" in redact_pii(text)


def test_misread_notes_are_corrected(session, monkeypatch):
    from click.testing import CliRunner

    from memee.cli_scope import sensitivity_cmd

    def add(content, realm="professional"):
        m = Memory(type="decision", title="A decision with a reason", content=content, tags=["x"],
                   sensitivity="confidential", realm=realm)
        session.add(m)
        session.commit()
        return m.id

    dated, phone = add("Chosen 2026-12-14"), add("Call 777 123 456")
    chosen, private = add("Someone marked this by hand"), add("Born 2026-12-14", "personal")
    monkeypatch.setattr("memee.storage.database.init_db", lambda *a: None)
    monkeypatch.setattr("memee.storage.database.get_session", lambda *a: session)
    monkeypatch.setattr(session, "close", lambda: None)
    assert "1 of 3" in CliRunner().invoke(sensitivity_cmd, []).output
    assert session.get(Memory, dated).sensitivity == "confidential"
    CliRunner().invoke(sensitivity_cmd, ["--apply"])
    levels = [session.get(Memory, i).sensitivity for i in (dated, phone, chosen, private)]
    assert levels == ["internal"] + ["confidential"] * 3


def test_project_name_does_not_drown_the_task():
    drop = brief_pick.without_name
    assert drop("Silent-Uboat: better sound", "SilentUboat") == "better sound"
    assert drop("SilentUboat", "SilentUboat") == "SilentUboat"


def test_two_different_hook_jobs_are_not_duplicates():
    from memee.doctor import _hook_job

    jobs = [_hook_job(c) for c in (
        '/x/.venv/bin/memee-hook-brief --project "$P" --fast', "A=1 /x/bin/memee brief --fast",
        "/x/bin/memee learn --catch-up", "memee learn --auto")]
    assert jobs == ["brief", "brief", "learn --catch-up", "learn --auto"]


def _vectors(session, monkeypatch, near):
    """Notes whose title is in ``near`` point the way the task does."""
    for m in session.query(Memory):
        m.embedding = [1.0, 0.0] if m.title in near else [0.0, 1.0]
    session.commit()
    monkeypatch.setattr("memee.engine.embeddings.embed_query", lambda *a, **k: [1.0, 0.0])


def test_a_task_nothing_fits_gets_no_notes(session, shop, monkeypatch):
    _vectors(session, monkeypatch, near=())
    assert _shown(smart_briefing(session, "/work/Shop", task=TASK)) == []
    monkeypatch.setenv("MEMEE_BRIEF_TASK_MIN", "0")
    assert len(_shown(smart_briefing(session, "/work/Shop", task=TASK))) == 8


def test_only_near_notes_are_shown_and_one_without_a_vector_needs_a_title_word(
        session, shop, monkeypatch):
    _vectors(session, monkeypatch, near=("Refunds need a human",))
    for title in ("The payment goes through twice", "Ship on Mondays"):
        m = Memory(type="decision", title=title, content="payment webhook deploy, decided later")
        session.add(m)
        session.flush()
        session.add(ProjectMemory(project_id=shop["home"].id, memory_id=m.id))
        m.embedding = None
    session.commit()
    text = "\n".join(_shown(smart_briefing(session, "/work/Shop", task=TASK)))
    assert "Refunds need a human" in text and "goes through twice" in text
    assert text.count("[mem:") == 2


def test_my_own_lesson_without_a_project_takes_part(session, shop, monkeypatch):
    for title, label in (("Read the pod logs after a payment deploy", None),
                         ("Payment webhook of one client only", "project")):
        session.add(Memory(type="lesson", title=title, content="payment webhook deploy detail",
                           context={"applies_to": label} if label else {}))
    session.flush()
    _vectors(session, monkeypatch, near=("Read the pod logs after a payment deploy",
                                         "Payment webhook of one client only"))
    text = "\n".join(_shown(smart_briefing(session, "/work/Shop", task=TASK)))
    assert "Read the pod logs" in text and "one client only" not in text


def test_a_failing_lesson_about_something_else_stays_out(session, shop, monkeypatch):
    session.add(Memory(type="lesson", title="Restart the payment printer", content="It jams.",
                       invalidation_count=4, tags=["printer"]))
    session.flush()
    _vectors(session, monkeypatch, near=())
    assert "printer" not in smart_briefing(session, "/work/Shop", task=TASK)
    _vectors(session, monkeypatch, near=("Restart the payment printer",))
    assert "it failed 4×" in smart_briefing(session, "/work/Shop", task=TASK)
