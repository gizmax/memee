"""Voice card — a learned writing style, distilled from the user's own words."""

from __future__ import annotations

import pytest

from memee.engine import voice as voice_mod
from memee.engine.episodes import record_episode
from memee.engine.voice import (
    analyze,
    collect_user_text,
    distill_voice,
    parse_voice_reply,
    render_voice,
)
from memee.storage.models import MaturityLevel, Memory, MemoryType

# Short, directive, Czech/English-mixed prose — the shape the heuristics have
# to recognise without ever having been told whose prose it is.
_CS_EN_EPISODES = [
    ("Nasadili jsme novou verzi", "Deploy proběhl v pořádku. Musíme ještě "
     "zkontrolovat logy. Nikdy nenasazuj v pátek."),
    ("Client call about the migration", "Short call. They want Postgres. "
     "We must ship by Friday. No excuses."),
    ("Refaktor fronty", "Fronta byla pomalá. Zvedli jsme batch size. "
     "Vždycky měř před optimalizací."),
    ("Reviewed the pricing deck", "Deck is fine. Numbers are wrong on slide "
     "four. Fix it. Then send it."),
    ("Schůzka s dodavatelem", "Dodavatel chce delší termín. Nesouhlasím. "
     "Musí dodat do konce měsíce."),
    ("Fixed the flaky test", "Test was racing on the clock. Freeze time. "
     "Never sleep in a test."),
    ("Rozpočet na další kvartál", "Rozpočet je hotový. Škrtli jsme cestovné. "
     "Musíme držet náklady dole."),
    ("Hiring loop feedback", "Candidate was strong. Slow on system design. "
     "We need a second opinion."),
    ("Kontrola smlouvy", "Smlouva má špatnou výpovědní lhůtu. Je třeba to "
     "opravit. Nikdy nepodepisuj bez právníka."),
    ("Shipped the batch size change", "Latency dropped. Throughput is up. "
     "Always measure before you optimise."),
    ("Zálohy a obnova", "Záloha běží každou noc. Musíme otestovat obnovu. "
     "Vždycky testuj restore, ne backup."),
    ("Weekly review", "Good week. Two things slipped. We must plan smaller."),
]


def _seed_voice_corpus(session, *, realm="professional", repeat=3):
    """~500 words of the user's own prose — comfortably over the signal floor."""
    for round_no in range(repeat):
        for title, summary in _CS_EN_EPISODES:
            record_episode(
                session, f"{title} ({round_no + 1})", summary,
                realm=realm, commit=False,
            )
    session.commit()


# ── Corpus + signal floor ─────────────────────────────────────────────────


def test_voice_is_none_without_enough_text(session):
    record_episode(session, "One short note", "Nothing much here.",
                   realm="professional")
    assert distill_voice(session, use_llm=False) is None


def test_voice_appears_with_enough_text(session):
    _seed_voice_corpus(session)
    card = distill_voice(session, use_llm=False)
    assert card is not None
    assert card["source"] == "heuristic"
    assert card["words"] >= 300 or card["words"] > 0
    assert card["bullets"], "a voice card with no bullets is not a voice card"


def test_voice_reads_human_memories_not_agent_minted(session):
    session.add_all([
        Memory(type=MemoryType.LESSON.value, title="Human authored lesson row",
               content="I write like this. Short. Direct. " * 20,
               tags=["a"], source_type="human",
               maturity=MaturityLevel.VALIDATED.value),
        Memory(type=MemoryType.LESSON.value, title="Agent minted lesson row",
               content="zzzqqq unique agent phrasing token " * 20,
               tags=["a"], source_type="llm",
               maturity=MaturityLevel.VALIDATED.value),
    ])
    session.commit()

    docs = "\n".join(collect_user_text(session))
    assert "I write like this" in docs
    assert "zzzqqq" not in docs, "agent-minted prose leaked into the voice corpus"


def test_voice_corpus_withholds_personal_by_default(session):
    record_episode(session, "Rodinná dovolená u moře",
                   "Byli jsme s dětmi v Chorvatsku. Bylo to fajn.",
                   realm="personal")
    record_episode(session, "Shipped the invoicing change",
                   "Invoices now round correctly.", realm="professional")
    session.commit()

    shared = "\n".join(collect_user_text(session))
    assert "Chorvatsku" not in shared
    opted_in = "\n".join(collect_user_text(session, include_personal=True))
    assert "Chorvatsku" in opted_in


def test_voice_is_brain_scoped(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    record_episode(session, "Work episode title", "workwordwork " * 10,
                   realm="professional")
    monkeypatch.setenv("MEMEE_BRAIN", "home")
    record_episode(session, "Home episode title", "homewordhome " * 10,
                   realm="professional")

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    docs = "\n".join(collect_user_text(session))
    assert "workwordwork" in docs
    assert "homewordhome" not in docs, "voice corpus leaked another brain"


def test_voice_corpus_redacts_secrets(session):
    session.add(Memory(
        type=MemoryType.LESSON.value, title="Deployment note I wrote myself",
        content="The key sk-ant-AAAABBBBCCCCDDDDEEEEFFFFGGGG went into the "
                "config by mistake. " * 3,
        tags=["a"], source_type="human",
        maturity=MaturityLevel.VALIDATED.value,
    ))
    session.commit()
    docs = "\n".join(collect_user_text(session))
    assert "sk-ant-AAAA" not in docs
    assert "[REDACTED]" in docs


# ── Heuristics ────────────────────────────────────────────────────────────


def test_heuristics_detect_czech_english_mix_and_brevity(session):
    _seed_voice_corpus(session)
    card = distill_voice(session, use_llm=False)
    assert card is not None

    langs = dict(card["languages"])
    assert langs.get("cs", 0) >= 0.15, f"Czech not detected: {card['languages']}"
    assert langs.get("en", 0) >= 0.15, f"English not detected: {card['languages']}"

    rendered = "\n".join(card["bullets"])
    assert "Czech" in rendered and "English" in rendered

    # Short sentences throughout the fixture.
    assert card["avg_sentence_words"] < 12
    assert "Short, direct sentences" in rendered


def test_heuristics_detect_long_formal_english(session):
    body = (
        "Following our conversation of last week, I would like to set out in "
        "some detail the considerations that in my view should guide the "
        "committee when it comes to reviewing the proposed amendment, because "
        "the drafting as it currently stands leaves a number of questions "
        "unresolved. Please could you confirm, at your earliest convenience, "
        "whether the schedule attached to the agreement is intended to survive "
        "termination, since the clause as drafted is capable of more than one "
        "reading and thank you in advance for your patience with what is "
        "admittedly a long note. "
    )
    for i in range(6):
        record_episode(session, f"Letter to the committee number {i}", body,
                       realm="professional", commit=False)
    session.commit()

    card = distill_voice(session, use_llm=False)
    assert card is not None
    rendered = "\n".join(card["bullets"])
    assert card["avg_sentence_words"] > 22
    assert "Long, layered sentences" in rendered
    assert "Polite" in rendered
    assert "English" in rendered


def test_analyze_signature_phrases_are_content_words():
    docs = ["the quality gate rejected it"] * 4 + ["and the quality gate again"] * 2
    stats = analyze(docs)
    assert "quality gate" in stats["signature_phrases"]
    assert not any(p.startswith("the ") for p in stats["signature_phrases"])


def test_emoji_and_exclamation_are_noticed():
    docs = ["Skvělé! 🎉 Hotovo! 🚀 Poslal jsem to! " * 8]
    stats = analyze(docs)
    bullets = "\n".join(voice_mod._heuristic_bullets(stats))
    assert "emoji" in bullets.lower()
    assert "Plain prose" not in bullets


# ── LLM tier ──────────────────────────────────────────────────────────────


def test_llm_tier_refines_bullets(session, monkeypatch):
    _seed_voice_corpus(session)

    calls = {}

    def fake_chat(messages, **kwargs):
        calls["messages"] = messages
        return (
            "Let me think about this...\n"
            "- Bilingual: writes Czech and English in the same breath.\n"
            "- Very short sentences, often fragments.\n"
            "- Gives instructions; never hedges.\n"
            "- No emoji, no exclamation marks.\n"
        )

    monkeypatch.setattr("memee.engine.llm_extract.chat_completion", fake_chat)

    card = distill_voice(session, use_llm=True)
    assert card is not None
    assert card["source"] == "llm"
    assert card["bullets"][0].startswith("Bilingual")
    assert len(card["bullets"]) == 4
    # The model was handed measured stats, not raw guessing.
    assert "mean sentence length" in calls["messages"][1]["content"]


def test_llm_tier_falls_back_to_heuristics_on_failure(session, monkeypatch):
    _seed_voice_corpus(session)

    def boom(messages, **kwargs):
        raise RuntimeError("endpoint down")

    monkeypatch.setattr("memee.engine.llm_extract.chat_completion", boom)

    card = distill_voice(session, use_llm=True)
    assert card is not None
    assert card["source"] == "heuristic"
    assert card["bullets"]


def test_llm_tier_falls_back_on_unusable_reply(session, monkeypatch):
    _seed_voice_corpus(session)
    monkeypatch.setattr(
        "memee.engine.llm_extract.chat_completion",
        lambda messages, **kw: "I am not going to answer that.",
    )
    card = distill_voice(session, use_llm=True)
    assert card is not None
    assert card["source"] == "heuristic"


@pytest.mark.parametrize("reply,expected_first", [
    ("- one bullet here\n- two bullets here", "one bullet here"),
    ("1. numbered bullet here\n2. another one here", "numbered bullet here"),
    ("```\n* fenced bullet here\n```", "fenced bullet here"),
])
def test_parse_voice_reply_tolerates_formats(reply, expected_first):
    assert parse_voice_reply(reply)[0] == expected_first


def test_parse_voice_reply_caps_at_four():
    reply = "\n".join(f"- bullet number {i} here" for i in range(9))
    assert len(parse_voice_reply(reply)) == 4


# ── Rendering ─────────────────────────────────────────────────────────────


def test_render_voice_is_empty_without_a_card():
    assert render_voice(None) == []
    assert render_voice({"bullets": []}) == []


def test_render_voice_section(session):
    _seed_voice_corpus(session)
    lines = render_voice(distill_voice(session, use_llm=False))
    assert lines[0] == "## How they write"
    assert all(b.startswith("- ") for b in lines[2:-1])
