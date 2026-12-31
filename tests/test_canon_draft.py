"""Canon drafting — recurring theme → local model → the STAGING pen.

The load-bearing assertions here are all one shape: *a proposed rule never
reaches circulation on its own*. Everything else (parsing, gating, scoping)
exists so that promise survives a model that answers badly.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from memee.engine import canon_draft as cd
from memee.storage.models import MaturityLevel, Memory, MemoryType
from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED


# ── fixtures ──────────────────────────────────────────────────────────────


THEME = "invoicing"


def _theme_rows(session, n: int = 4, tag: str = THEME) -> list[Memory]:
    """``n`` circulating memories that all carry ``tag`` — a recurring theme."""
    from memee.engine.tag_index import sync_memory_tags

    rows = []
    for i in range(n):
        m = Memory(
            type=MemoryType.LESSON.value,
            title=f"Invoice {i} was disputed over the payment terms",
            content=(
                "The client disputed invoice "
                f"{i} because the payment terms were only agreed verbally. "
                "Re-confirming them in writing settled it within a day."
            ),
            tags=[tag, "clients"],
            maturity=MaturityLevel.TESTED.value,
        )
        session.add(m)
        session.flush()
        sync_memory_tags(session, m)
        rows.append(m)
    session.commit()
    return rows


_GOOD_RULE = {
    "type": "pattern",
    "title": "Confirm payment terms in writing before issuing an invoice",
    "content": (
        "Every disputed invoice in these notes was disputed over terms that "
        "were only agreed verbally. WHY: a written confirmation settles the "
        "dispute in a day instead of a month. WHEN: before any invoice goes "
        "out to a client."
    ),
    "tags": ["invoicing", "clients"],
}


def _reply(rules) -> str:
    return json.dumps({"rules": rules})


def _patch_model(monkeypatch, reply):
    """Replace the ONE endpoint seam. Tests never touch a real oMLX."""
    payload = reply if isinstance(reply, str) else _reply(reply)
    monkeypatch.setattr(
        "memee.engine.llm_extract.chat_completion",
        lambda messages, **kw: payload,
    )


def _staged(session) -> list[Memory]:
    return (
        session.query(Memory).filter(Memory.status == STATUS_STAGED).all()
    )


@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    """A DB the CLI actually resolves to. ``memee.cli`` calls ``init_db()`` with
    no argument, which reads ``config.settings.db_path`` — frozen at import —
    so the env var alone is not enough. Mirrors ``tests/test_staging.py``."""
    from memee import config
    from memee.storage.database import get_engine, init_db

    db = tmp_path / "cli.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db))
    monkeypatch.setattr(config.settings, "db_path", db)
    init_db(get_engine(db))
    return db


def _cli_session(db):
    from memee.storage.database import get_engine, get_session

    return get_session(get_engine(db))


def _run(args):
    from memee.cli import cli

    return CliRunner().invoke(cli, args)


# ── drafting ──────────────────────────────────────────────────────────────


def test_drafts_a_rule_from_the_theme(session, monkeypatch):
    _theme_rows(session)
    _patch_model(monkeypatch, [_GOOD_RULE])

    drafts = cd.draft_canon_for_theme(session, THEME)
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft["type"] == "pattern"
    assert "payment terms" in draft["title"]
    # Ours, not the model's: the theme + the batch marker.
    assert THEME in draft["tags"] and cd.DRAFT_TAG in draft["tags"]
    assert draft["from_memories"]


def test_digest_carries_the_notes_and_is_redacted(session):
    rows = _theme_rows(session, n=2)
    rows[0].content = "token sk-ant-api03-AAAABBBBCCCCDDDDEEEEFFFFGGGGHHHH1111"
    session.commit()
    digest = cd.build_digest(cd.theme_memories(session, THEME), THEME)
    assert "disputed" in digest
    assert "sk-ant-api03-AAAABBBB" not in digest


def test_no_model_no_drafts(session, monkeypatch):
    """The endpoint is down. There is deliberately no heuristic fallback."""
    from memee.engine.llm_extract import LLMError

    _theme_rows(session)

    def _boom(messages, **kw):
        raise LLMError("endpoint unreachable")

    monkeypatch.setattr("memee.engine.llm_extract.chat_completion", _boom)
    assert cd.draft_canon_for_theme(session, THEME) == []
    result = cd.propose_canon(session, tags=[THEME])
    assert result["counts"]["staged"] == 0
    assert _staged(session) == []


def test_use_llm_false_drafts_nothing(session, monkeypatch):
    _theme_rows(session)
    _patch_model(monkeypatch, [_GOOD_RULE])
    assert cd.draft_canon_for_theme(session, THEME, use_llm=False) == []


def test_malformed_model_json_is_tolerated(session, monkeypatch):
    _theme_rows(session)
    _patch_model(monkeypatch, "I think the rule is: always confirm terms.")
    assert cd.draft_canon_for_theme(session, THEME) == []


def test_partially_malformed_items_are_dropped_not_repaired(session, monkeypatch):
    _theme_rows(session)
    _patch_model(monkeypatch, [
        {"type": "pattern", "title": "no body here at all"},   # no content
        {"type": "pattern", "title": "tiny", "content": "x" * 90},  # title too short
        "not even an object",
        _GOOD_RULE,
    ])
    drafts = cd.draft_canon_for_theme(session, THEME)
    assert [d["title"] for d in drafts] == [_GOOD_RULE["title"]]


def test_bare_array_reply_is_parsed(session, monkeypatch):
    _theme_rows(session)
    _patch_model(monkeypatch, json.dumps([_GOOD_RULE]))
    assert len(cd.draft_canon_for_theme(session, THEME)) == 1


def test_unknown_type_falls_back_to_pattern(session, monkeypatch):
    _theme_rows(session)
    _patch_model(monkeypatch, [dict(_GOOD_RULE, type="rule-of-thumb")])
    assert cd.draft_canon_for_theme(session, THEME)[0]["type"] == "pattern"


def test_max_rules_is_honoured(session, monkeypatch):
    _theme_rows(session)
    _patch_model(monkeypatch, [
        dict(_GOOD_RULE, title=f"Confirm the payment terms variant {i} in writing")
        for i in range(6)
    ])
    assert len(cd.draft_canon_for_theme(session, THEME, max_rules=2)) == 2


def test_empty_theme_drafts_nothing(session, monkeypatch):
    _patch_model(monkeypatch, [_GOOD_RULE])
    assert cd.draft_canon_for_theme(session, "nothing-here") == []


# ── the promise: staged, never live ───────────────────────────────────────


def test_drafts_land_staged_and_are_invisible(session, monkeypatch):
    _theme_rows(session)
    _patch_model(monkeypatch, [_GOOD_RULE])

    result = cd.propose_canon(session, tags=[THEME])
    assert result["counts"]["staged"] == 1

    staged = _staged(session)
    assert len(staged) == 1
    memory = staged[0]
    assert memory.status == STATUS_STAGED

    # Invisible to the read chokepoint every surface goes through…
    from memee.storage.staging import active_memories
    visible = active_memories(session.query(Memory)).all()
    assert memory.id not in [m.id for m in visible]

    # …to search…
    from memee.engine.search import search_memories
    hits = search_memories(session, "payment terms in writing", limit=20)
    assert memory.id not in [h.get("id") for h in hits]

    # …and to the briefing.
    from memee.engine.router import smart_briefing
    brief = smart_briefing(session, task="issue an invoice")
    assert memory.title not in brief

    # But `memee stage list` sees it.
    from memee.storage.staging import staged_memories
    assert memory.id in [m.id for m in staged_memories(session.query(Memory)).all()]


def test_no_parameter_makes_a_draft_active(session, monkeypatch):
    """``stage_draft`` has no 'go live' switch — the status is hard-coded."""
    _theme_rows(session)
    out = cd.stage_draft(session, dict(_GOOD_RULE, from_memories=[]), THEME,
                         commit=True)
    assert out["status"] == "staged"
    assert session.get(Memory, out["id"]).status == STATUS_STAGED


def test_provenance_and_evidence_chain_are_set(session, monkeypatch):
    rows = _theme_rows(session)
    _patch_model(monkeypatch, [_GOOD_RULE])

    cd.propose_canon(session, tags=[THEME])
    memory = _staged(session)[0]

    assert memory.source_type == "llm"          # 0.8× confidence
    assert memory.source_agent                  # provenance stamped
    chain = memory.evidence_chain or []
    assert chain and chain[0]["kind"] == "canon_draft"
    assert chain[0]["theme"] == THEME
    assert set(chain[0]["from_memories"]) <= {m.id for m in rows}
    assert chain[0]["from_memories"]


def test_every_staged_draft_is_audited(session, monkeypatch):
    _theme_rows(session)
    _patch_model(monkeypatch, [_GOOD_RULE])
    cd.propose_canon(session, tags=[THEME])

    from memee.storage.models import AuditEvent
    memory = _staged(session)[0]
    events = session.query(AuditEvent).filter(
        AuditEvent.memory_id == memory.id
    ).all()
    assert [e.action for e in events] == ["record"]


def test_staged_drafts_can_be_committed_by_a_human(cli_db, monkeypatch):
    """The pen's exit is the existing verb — drafting adds no new door."""
    session = _cli_session(cli_db)
    _theme_rows(session)
    _patch_model(monkeypatch, [_GOOD_RULE])
    cd.propose_canon(session, tags=[THEME])
    memory_id = _staged(session)[0].id
    session.close()

    result = _run(["stage", "commit", memory_id[:8]])
    assert result.exit_code == 0, result.output
    assert _cli_session(cli_db).get(Memory, memory_id).status == STATUS_ACTIVE


# ── the gate ──────────────────────────────────────────────────────────────


def test_quality_gate_rejects_are_skipped_and_counted(session, monkeypatch):
    _theme_rows(session)
    # Passes our own shape checks (long title, long body) but the gate rejects
    # it: a TODO is not organizational knowledge.
    bad = {
        "type": "pattern",
        "title": "todo: figure out the invoicing thing at some point",
        "content": "todo: figure out the invoicing thing at some point later",
        "tags": [],
    }
    _patch_model(monkeypatch, [bad])
    result = cd.propose_canon(session, tags=[THEME])
    assert result["counts"]["staged"] == 0
    assert result["counts"]["rejected"] == 1
    assert _staged(session) == []


def test_near_duplicate_of_an_existing_memory_is_skipped(session, monkeypatch):
    """A model paraphrase of stored knowledge is not new canon — and it must
    not rewrite the human-written body either."""
    from memee.engine.tag_index import sync_memory_tags

    existing = Memory(
        type=MemoryType.PATTERN.value,
        title=_GOOD_RULE["title"],
        content="Agreed terms go in an email before the invoice is raised.",
        tags=["invoicing", "clients"],
    )
    session.add(existing)
    session.flush()
    sync_memory_tags(session, existing)
    session.commit()
    before = existing.content

    _theme_rows(session)
    _patch_model(monkeypatch, [_GOOD_RULE])
    result = cd.propose_canon(session, tags=[THEME])

    assert result["counts"]["staged"] == 0
    assert result["counts"]["duplicate"] == 1
    assert _staged(session) == []
    session.refresh(existing)
    assert existing.content == before


def test_hard_blocked_content_is_never_staged(session, monkeypatch):
    _theme_rows(session)
    blocked = {
        "type": "pattern",
        "title": "Keep the client passport number on file for invoicing",
        "content": (
            "Store the passport number 123456789 and the national ID "
            "on the invoice record so billing can verify identity later."
        ),
        "tags": ["invoicing"],
    }
    _patch_model(monkeypatch, [blocked])
    result = cd.propose_canon(session, tags=[THEME])
    assert result["counts"]["blocked"] == 1
    assert result["counts"]["staged"] == 0
    assert _staged(session) == []


def test_f4_refused_realm_is_never_staged(session, monkeypatch):
    """A brain whose policy forbids the draft's realm gets no row at all."""
    _theme_rows(session)
    _patch_model(monkeypatch, [_GOOD_RULE])
    monkeypatch.setattr(
        "memee.plugins.check_write_allowed",
        lambda memory, session=None: (False, "the professional realm is disabled"),
    )
    result = cd.propose_canon(session, tags=[THEME])
    assert result["counts"]["refused"] == 1
    assert result["counts"]["staged"] == 0
    assert _staged(session) == []


# ── scoping ───────────────────────────────────────────────────────────────


def test_theme_memories_are_brain_scoped(session, monkeypatch):
    """A theme in another brain is not evidence for this brain's canon."""
    from memee.engine.tag_index import sync_memory_tags
    from memee.storage.models import Brain

    session.add(Brain(id="other", name="other", slug="other"))
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "other")
    foreign = Memory(
        type=MemoryType.LESSON.value,
        title="Foreign brain invoicing note that must not leak",
        content="This belongs to a different brain entirely and is not ours.",
        tags=[THEME],
    )
    session.add(foreign)
    session.flush()
    sync_memory_tags(session, foreign)
    session.commit()
    assert foreign.brain_id == "other"

    monkeypatch.delenv("MEMEE_BRAIN", raising=False)
    ours = _theme_rows(session, n=2)
    found = cd.theme_memories(session, THEME)
    ids = {m.id for m in found}
    assert foreign.id not in ids
    assert ids == {m.id for m in ours}


def test_staged_memories_are_not_evidence(session):
    """Drafts must not feed the next round of drafts."""
    from memee.engine.tag_index import sync_memory_tags

    rows = _theme_rows(session, n=2)
    pen = Memory(
        type=MemoryType.PATTERN.value,
        title="A staged draft about invoicing already in the pen",
        content="Not in circulation, so it is not evidence for anything.",
        tags=[THEME],
        status=STATUS_STAGED,
    )
    session.add(pen)
    session.flush()
    sync_memory_tags(session, pen)
    session.commit()

    ids = {m.id for m in cd.theme_memories(session, THEME)}
    assert ids == {m.id for m in rows}


def test_untagged_index_falls_back_to_json_tags(session, monkeypatch):
    """A row written straight through the ORM (no MemoryTag entry) still counts."""
    session.add(Memory(
        type=MemoryType.LESSON.value,
        title="Raw row with JSON tags and no index entry at all",
        content="Inserted without sync_memory_tags, as a fixture or old pack.",
        tags=[THEME],
    ))
    session.commit()
    assert len(cd.theme_memories(session, THEME)) == 1


# ── dry run, kill switch, CLI ─────────────────────────────────────────────


def test_dry_run_writes_nothing(session, monkeypatch):
    _theme_rows(session)
    _patch_model(monkeypatch, [_GOOD_RULE])

    before = session.query(Memory).count()
    result = cd.propose_canon(session, tags=[THEME], commit=False)
    assert result["dry_run"] is True
    assert result["counts"]["drafted"] == 1
    assert result["counts"]["staged"] == 0
    assert session.query(Memory).count() == before
    assert _staged(session) == []
    assert "Dry run" in cd.format_proposal(result)


def test_kill_switch_disables_everything(session, monkeypatch):
    _theme_rows(session)
    _patch_model(monkeypatch, [_GOOD_RULE])
    monkeypatch.setenv("MEMEE_CANON_DRAFT", "0")

    assert cd.enabled() is False
    assert cd.draft_canon_for_theme(session, THEME) == []
    result = cd.propose_canon(session, tags=[THEME])
    assert result["disabled"] is True
    assert _staged(session) == []
    assert "off" in cd.format_proposal(result)


def test_insight_llm_kill_switch_also_disables_drafting(session, monkeypatch):
    monkeypatch.setenv("MEMEE_INSIGHT_LLM", "0")
    assert cd.enabled() is False


def test_themes_default_to_the_briefs_recurring_tags(session, monkeypatch):
    """With no --tag, the themes come from `memee insight` itself."""
    _theme_rows(session, n=3)
    seen: list[str] = []

    def _capture(messages, **kw):
        seen.append(messages[-1]["content"])
        return _reply([_GOOD_RULE])

    monkeypatch.setattr("memee.engine.llm_extract.chat_completion", _capture)
    result = cd.propose_canon(session)
    assert [t["tag"] for t in result["themes"]]
    assert any(THEME in text for text in seen)


def test_cli_propose_stages_and_prints_the_next_step(cli_db, monkeypatch):
    session = _cli_session(cli_db)
    _theme_rows(session)
    session.close()
    _patch_model(monkeypatch, [_GOOD_RULE])

    result = _run(["insight", "propose", "--tag", THEME])
    assert result.exit_code == 0, result.output
    assert "staged" in result.output
    assert "memee stage list" in result.output
    assert len(_staged(_cli_session(cli_db))) == 1


def test_cli_dry_run_writes_nothing(cli_db, monkeypatch):
    session = _cli_session(cli_db)
    _theme_rows(session)
    session.close()
    _patch_model(monkeypatch, [_GOOD_RULE])

    result = _run(["insight", "propose", "--tag", THEME, "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "Dry run" in result.output
    assert _staged(_cli_session(cli_db)) == []


def test_cli_no_llm_says_so_and_writes_nothing(cli_db, monkeypatch):
    session = _cli_session(cli_db)
    _theme_rows(session)
    session.close()
    _patch_model(monkeypatch, [_GOOD_RULE])

    result = _run(["insight", "propose", "--tag", THEME, "--no-llm"])
    assert result.exit_code == 0, result.output
    assert "no heuristic fallback" in result.output
    assert _staged(_cli_session(cli_db)) == []


def test_existing_insight_subcommands_still_work(cli_db):
    assert _run(["insight", "show"]).exit_code == 0
    assert _run(["insight", "--help"]).exit_code == 0


def test_a_deprecated_memory_is_never_evidence_for_a_draft(session, monkeypatch):
    """A lesson is retired because it turned out to be WRONG. Feeding it to
    the model as evidence would launder a retracted claim back into the pen."""
    rows = _theme_rows(session, n=3)
    for m in rows:
        m.maturity = MaturityLevel.DEPRECATED.value
    session.commit()

    assert cd.theme_memories(session, THEME) == []

    _patch_model(monkeypatch, [_GOOD_RULE])
    result = cd.propose_canon(session, tags=[THEME])
    assert result["counts"]["drafted"] == 0
    assert _staged(session) == []

    # One live note under the theme is enough to draft again — and it is the
    # only one the digest may quote.
    live = _theme_rows(session, n=1)[0]
    live.title = "The live note about payment terms on invoices"
    session.commit()
    digest = cd.build_digest(cd.theme_memories(session, THEME), THEME)
    assert "The live note" in digest
    assert "was disputed over the payment terms" not in digest


def test_dedup_never_reports_another_brains_memory(session, monkeypatch):
    """A rule stored ONLY in another brain must not make this brain's draft a
    'duplicate' — that both loses the draft and discloses the other brain."""
    from memee.engine.quality_gate import _invalidate_dedup_cache
    from memee.engine.tag_index import sync_memory_tags
    from memee.storage.brains import ensure_brain

    ensure_brain(session, "work")
    ensure_brain(session, "home")
    foreign = Memory(
        type=MemoryType.PATTERN.value,
        title=_GOOD_RULE["title"],
        content="the other brain's own body, which must not be touched",
        tags=["invoicing", "clients"],
        brain_id="home",
    )
    session.add(foreign)
    session.flush()
    sync_memory_tags(session, foreign)
    session.commit()
    before = foreign.content
    monkeypatch.setenv("MEMEE_BRAIN", "work")
    _invalidate_dedup_cache()

    for m in _theme_rows(session):
        m.brain_id = "work"
    session.commit()
    _patch_model(monkeypatch, [_GOOD_RULE])
    result = cd.propose_canon(session, tags=[THEME])

    assert result["counts"]["duplicate"] == 0
    assert result["counts"]["staged"] == 1
    session.refresh(foreign)
    assert foreign.content == before
