"""Messages typed while the agent works, conversation excerpts, episode titles."""

import json

from memee.engine import embeddings
from memee.engine.session_llm import condense_transcript
from memee.engine.transcript import Turn, _episode_title, parse_transcript


def _queued(prompt, **extra):
    return {"type": "attachment", "attachment": {
        "type": "queued_command", "commandMode": "prompt", "prompt": prompt, **extra}}


def _write(path, entries):
    path.write_text("\n".join(json.dumps(e) for e in entries))
    return path


def test_messages_sent_while_working_are_turns(tmp_path):
    human = {"origin": {"kind": "human"}}
    f = _write(tmp_path / "s.jsonl", [
        {"type": "user", "message": {"role": "user", "content": "build the menu"}},
        _queued("the glass is missing in the menu", humanTurn=True),
        _queued([{"type": "text", "text": "and make it bigger"}], **human),
        _queued("<agent-message from=\"x\">report</agent-message>", **human),
        _queued("a scheduled prompt nobody typed"),
        {**_queued("typed to a subagent", humanTurn=True), "isSidechain": True},
        {"type": "attachment", "attachment": {
            "type": "queued_command", "commandMode": "task-notification", "prompt": "done"}},
        {"type": "user", "message": {"role": "user", "content": "<authored-by-others/>\nThe summary has"}},
        {"type": "api-request-blob", "message": {
            "role": "user", "content": "The user sent a new message while you were working: x"}},
    ])
    assert [t.text for t in parse_transcript(f)] == [
        "build the menu", "the glass is missing in the menu", "and make it bigger"]


def test_a_coding_session_gives_the_model_its_conversation(tmp_path):
    def say(role, text):
        return {"type": role, "message": {"role": role, "content": text}}

    f = _write(tmp_path / "s.jsonl", [
        say("user", "which name goes first"), say("assistant", "Looking at the file."),
        say("assistant", "The event name goes first, the time after it."),
        say("user", "good, ship it"), say("assistant", "Shipped."),
    ])
    digest, _ = condense_transcript(f)
    assert "User: which name goes first\nAssistant: The event name goes first" in digest
    assert "Looking at the file" not in digest


def test_episode_title_says_something():
    def title(*texts):
        return _episode_title([Turn("user", t) for t in texts])

    assert title("[Image: original 1928x1984, displayed at 1904x1959", "put the e-mail on the web") == \
        "put the e-mail on the web"
    assert title("# BRIEF (from Ann)\n\nMake the ship turn faster in shallow water.") == \
        "Make the ship turn faster in shallow water"
    assert title("fix my shell", "a longer message that came later") == "fix my shell"
    assert title("# Release notes") == "Release notes"
    assert title("🎉🎉🎉🎉🎉🎉🎉🎉🎉🎉", "4830294831") == ""


def test_gpu_cache_is_released_only_past_the_limit(monkeypatch):
    import sys
    from types import SimpleNamespace as NS

    freed = []
    size = {"driver": 0}
    mps = NS(driver_allocated_memory=lambda: size["driver"], current_allocated_memory=lambda: 0,
             empty_cache=lambda: freed.append(1))
    fake = NS(backends=NS(mps=NS(is_available=lambda: True)), mps=mps)
    monkeypatch.setitem(sys.modules, "torch", fake)
    embeddings._release_gpu_cache()
    size["driver"] = embeddings._GPU_CACHE_LIMIT + 1
    embeddings._release_gpu_cache()
    assert freed == [1]


def _session_in(tmp_path, project):
    def say(role, text):
        return {"type": role, "message": {"role": role, "content": text}}

    return _write(tmp_path / "s.jsonl", [
        say("user", "No, never write the report without the totals at the top of it."),
        say("assistant", "Understood, the totals now stand at the top of the report. " * 5),
        say("user", "Good, and now send it to the whole team before the meeting."),
        say("assistant", "Sent, everyone on the list has it. " * 8),
    ])


def test_excluded_and_scratch_sessions_leave_no_trace(session, tmp_path, monkeypatch):
    from memee.config import settings
    from memee.engine.transcript import learn_from_transcript
    from memee.storage.models import Episode, Memory

    f = _session_in(tmp_path, "")
    monkeypatch.setattr(settings, "db_path", tmp_path / "memee.db")
    (tmp_path / "learn-exclude").write_text("# nightly harness\n/srv/selftest\n\n/srv/demo-*  # demos\n")
    for project in ("/srv/selftest/20261201/good", "/srv/demo-7"):
        assert learn_from_transcript(session, f, project=project, session_id=project)["excluded"]
    assert session.query(Episode).count() == session.query(Memory).count() == 0
    learn_from_transcript(session, f, project=str(tmp_path), session_id="scratch")
    assert session.query(Episode).count() == 0
    learn_from_transcript(session, f, project="/srv/atlas", session_id="real")
    assert session.query(Episode).count() == 1


def test_profile_is_not_drawn_from_test_runs(session, tmp_path, monkeypatch):
    from memee.config import settings
    from memee.engine import profile_synth
    from memee.engine.episodes import record_episode
    from memee.storage.models import utcnow

    monkeypatch.setattr(settings, "db_path", tmp_path / "memee.db")
    (tmp_path / "learn-exclude").write_text("/srv/selftest")
    record_episode(session, "Harness checked the fixture", project="/srv/selftest/1")
    record_episode(session, "Atlas menu shipped to people", project="/srv/atlas")
    lines = str(profile_synth.gather_evidence(session, utcnow()))
    assert "Atlas menu" in lines and "Harness" not in lines
