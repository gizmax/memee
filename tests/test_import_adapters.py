"""Import-adapter robustness (loop iter 6, agent R).

The readers ingest another agent's export. A malformed timestamp or a JSONL
file must degrade gracefully — keep the conversation, skip only the bad bit —
never discard content or crash.
"""

from __future__ import annotations

import json

from memee.engine.import_adapters import chatgpt, claude, generic


def test_generic_reads_multiline_jsonl(tmp_path):
    """A real .jsonl (one object per line) must be parsed line-by-line, not
    dropped by a whole-file json.loads that fails on line 2."""
    p = tmp_path / "chat.jsonl"
    p.write_text(
        json.dumps({"role": "user", "text": "first turn about deploys"}) + "\n"
        + json.dumps({"role": "assistant", "text": "second turn reply"}) + "\n",
        encoding="utf-8",
    )
    convs = generic.load(str(tmp_path))
    assert len(convs) == 1, "the multi-line jsonl conversation was dropped"
    texts = " ".join(t.text for t in convs[0].turns)
    assert "first turn about deploys" in texts
    assert "second turn reply" in texts


def test_generic_jsonl_skips_only_the_bad_line(tmp_path):
    p = tmp_path / "chat.jsonl"
    p.write_text(
        json.dumps({"role": "user", "text": "good line one here"}) + "\n"
        + "{ not valid json\n"
        + json.dumps({"role": "assistant", "text": "good line two here"}) + "\n",
        encoding="utf-8",
    )
    convs = generic.load(str(tmp_path))
    assert len(convs) == 1
    texts = " ".join(t.text for t in convs[0].turns)
    assert "good line one" in texts and "good line two" in texts


def _write_chatgpt(tmp_path, create_time):
    data = [{
        "id": "c1", "title": "A real conversation", "create_time": create_time,
        "mapping": {
            "u": {"message": {"author": {"role": "user"},
                              "content": {"content_type": "text",
                                          "parts": ["keep this content please"]}}},
        },
    }]
    p = tmp_path / "conversations.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return tmp_path


def test_chatgpt_absurd_timestamp_keeps_the_conversation(tmp_path):
    """An out-of-range create_time must degrade to no-timestamp, not discard the
    whole conversation (OverflowError from datetime.fromtimestamp)."""
    convs = chatgpt.load(str(_write_chatgpt(tmp_path, 1e300)))
    assert len(convs) == 1, "an absurd timestamp discarded the conversation"
    assert "keep this content" in " ".join(t.text for t in convs[0].turns)


def test_claude_absurd_timestamp_keeps_the_conversation(tmp_path):
    data = [{
        "uuid": "u1", "name": "A real conversation",
        "created_at": 1e300,
        "chat_messages": [
            {"sender": "human", "text": "keep this claude content"},
        ],
    }]
    p = tmp_path / "conversations.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    convs = claude.load(str(tmp_path))
    assert len(convs) == 1
    assert "keep this claude content" in " ".join(t.text for t in convs[0].turns)
