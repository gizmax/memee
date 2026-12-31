"""Layer 0.8 — the conscience: warn before repeating a known mistake.

The briefing runs on ``UserPromptSubmit``, so ``task`` is the prompt the
user just typed. Layer 0.8 is the one block that answers "has this exact
thing gone wrong here before?" rather than "what does the org know?".

Invariants exercised here:
  * a failing lesson *related to the task* renders as a warning;
  * an equally-failing but unrelated lesson does not;
  * an unresolved contradiction names both sides;
  * a critical anti-pattern already rendered by Layer 0 is never repeated;
  * brain / staging / realm scoping is the same chokepoint every layer uses;
  * the block respects ``token_budget``;
  * ``MEMEE_NO_CONSCIENCE=1`` (and ``MEMEE_QUIET=1``) silence it;
  * the compact hook render keeps the bullet.
"""

from __future__ import annotations

import pytest

from memee.cli import _to_compact
from memee.engine.citations import short_hash
from memee.engine.router import (
    CONSCIENCE_MAX_BULLETS,
    _count_tokens,
    smart_briefing,
)
from memee.storage.brains import ensure_brain
from memee.storage.models import (
    AntiPattern,
    MaturityLevel,
    Memory,
    MemoryConnection,
    MemoryType,
)
from memee.storage.staging import STATUS_STAGED

CONSCIENCE_HEADER = "Known failures for this task:"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Layer 0.8 reads env at call time; neighbouring tests may have set it."""
    for var in (
        "MEMEE_QUIET",
        "MEMEE_NO_CONSCIENCE",
        "MEMEE_NO_LAYER0",
        "MEMEE_NO_PINNED",
        "MEMEE_BRAIN",
    ):
        monkeypatch.delenv(var, raising=False)


def _failing(
    session,
    title,
    content,
    tags,
    *,
    inval=4,
    val=1,
    brain_id=None,
    status=None,
    maturity=MaturityLevel.VALIDATED.value,
):
    """A lesson the evidence says stopped holding."""
    kwargs = {}
    if brain_id is not None:
        kwargs["brain_id"] = brain_id
    if status is not None:
        kwargs["status"] = status
    m = Memory(
        type=MemoryType.LESSON.value,
        title=title,
        content=content,
        tags=tags,
        confidence_score=0.4,
        maturity=maturity,
        validation_count=val,
        invalidation_count=inval,
        **kwargs,
    )
    session.add(m)
    session.commit()
    return m


def _conflicting_pair(session, title_a, title_b, content, tags):
    """Two memories flagged as contradicting each other, plus the edge."""
    a = Memory(
        type=MemoryType.PATTERN.value, title=title_a, content=content,
        tags=tags, confidence_score=0.8,
        maturity=MaturityLevel.CANON.value, has_conflict=True,
    )
    b = Memory(
        type=MemoryType.PATTERN.value, title=title_b, content=content,
        tags=tags, confidence_score=0.7,
        maturity=MaturityLevel.CANON.value, has_conflict=True,
    )
    session.add_all([a, b])
    session.flush()
    session.add(
        MemoryConnection(
            source_id=a.id, target_id=b.id,
            relationship_type="contradicts", strength=0.9,
        )
    )
    session.commit()
    return a, b


# ── signal 1: failing lessons ──────────────────────────────────────────


def test_related_failing_lesson_is_warned_about(session):
    m = _failing(
        session,
        "Retry the webhook delivery three times on timeout",
        "Retrying a webhook on timeout looked safe but duplicated payments.",
        ["webhook", "retry", "payments"],
    )

    brief = smart_briefing(session, task="add webhook retry on timeout")

    assert CONSCIENCE_HEADER in brief, brief
    assert "You tried" in brief
    assert "Retry the webhook delivery three times on timeout" in brief
    assert "it failed 4×" in brief
    assert f"[mem:{short_hash(m.id)}]" in brief


def test_unrelated_failing_lesson_stays_out(session):
    _failing(
        session,
        "Cache the tenant invoice PDF on the shared volume",
        "Caching invoice PDFs on the shared volume served stale documents.",
        ["billing", "invoice", "pdf"],
    )

    brief = smart_briefing(session, task="add webhook retry on timeout")

    assert CONSCIENCE_HEADER not in brief, brief
    assert "Cache the tenant invoice PDF" not in brief


def test_lesson_below_the_failing_ratio_stays_out(session):
    """Invalidated 3× but confirmed 10× is contested, not failing."""
    _failing(
        session,
        "Retry the webhook delivery three times on timeout",
        "Retrying a webhook on timeout is usually right.",
        ["webhook", "retry"],
        inval=3,
        val=10,
    )

    brief = smart_briefing(session, task="add webhook retry on timeout")
    assert CONSCIENCE_HEADER not in brief, brief


def test_deprecated_and_staged_failing_lessons_stay_out(session):
    _failing(
        session,
        "Retry the webhook delivery three times on timeout",
        "Retrying a webhook on timeout duplicated payments.",
        ["webhook", "retry"],
        maturity=MaturityLevel.DEPRECATED.value,
    )
    _failing(
        session,
        "Queue the webhook retry in a background worker",
        "Queueing the webhook retry in a worker duplicated payments.",
        ["webhook", "retry"],
        status=STATUS_STAGED,
    )

    brief = smart_briefing(session, task="add webhook retry on timeout")
    assert CONSCIENCE_HEADER not in brief, brief


# ── signal 2: unresolved contradictions ────────────────────────────────


def test_contradiction_pair_is_named(session):
    a, b = _conflicting_pair(
        session,
        "Webhook handlers stay idempotent by design",
        "Webhook handlers may assume at-most-once delivery",
        "Two rules about webhook delivery semantics.",
        ["webhook", "delivery"],
    )

    brief = smart_briefing(session, task="write a webhook handler")

    assert CONSCIENCE_HEADER in brief, brief
    assert "disagrees with itself" in brief
    assert "Webhook handlers stay idempotent by design" in brief
    assert "Webhook handlers may assume at-most-once delivery" in brief
    assert f"[mem:{short_hash(a.id)}]" in brief
    # One line for the pair, not one per side.
    assert brief.count("disagrees with itself") == 1
    assert b.id  # counterparty row is real, not a dangling FK


def test_conflict_without_a_counterparty_edge_is_skipped(session):
    m = Memory(
        type=MemoryType.PATTERN.value,
        title="Webhook handlers stay idempotent by design",
        content="A rule about webhook delivery semantics.",
        tags=["webhook", "delivery"],
        confidence_score=0.8,
        maturity=MaturityLevel.CANON.value,
        has_conflict=True,
    )
    session.add(m)
    session.commit()

    brief = smart_briefing(session, task="write a webhook handler")
    assert "disagrees with itself" not in brief, brief


# ── no duplication of Layer 0 ──────────────────────────────────────────


def test_critical_antipattern_is_not_duplicated_from_layer0(session):
    """A critical AP that is *also* failing renders once, under Layer 0."""
    m = _failing(
        session,
        "Webhook retries without an idempotency key duplicate payments",
        "Duplicate charges follow a webhook retry with no idempotency key.",
        ["webhook", "retry", "payments"],
        maturity=MaturityLevel.CANON.value,
    )
    m.type = MemoryType.ANTI_PATTERN.value
    session.add(
        AntiPattern(
            memory_id=m.id, severity="critical",
            trigger="retrying a webhook", consequence="duplicate charges",
        )
    )
    session.commit()

    brief = smart_briefing(session, task="add webhook retry on timeout")

    assert "Critical anti-patterns in scope:" in brief, brief
    assert brief.count(
        "Webhook retries without an idempotency key duplicate payments"
    ) == 1, brief
    assert "You tried" not in brief, brief


# ── scoping ────────────────────────────────────────────────────────────


def test_conscience_is_brain_scoped(session, monkeypatch):
    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()
    _failing(
        session,
        "Retry the webhook delivery three times on timeout",
        "Retrying a webhook on timeout duplicated payments.",
        ["webhook", "retry"],
        brain_id="work",
    )

    monkeypatch.setenv("MEMEE_BRAIN", "home")
    brief = smart_briefing(session, task="add webhook retry on timeout")
    assert CONSCIENCE_HEADER not in brief, (
        "another brain's failing lesson leaked through Layer 0.8\n" + brief
    )

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    brief = smart_briefing(session, task="add webhook retry on timeout")
    assert CONSCIENCE_HEADER in brief, brief


def test_contradiction_counterparty_is_brain_scoped(session, monkeypatch):
    """The ``contradicts`` edge is a raw FK — it must not cross brains."""
    ensure_brain(session, "work")
    ensure_brain(session, "home")
    session.commit()
    a = Memory(
        type=MemoryType.PATTERN.value,
        title="Webhook handlers stay idempotent by design",
        content="A rule about webhook delivery semantics.",
        tags=["webhook", "delivery"], confidence_score=0.8,
        maturity=MaturityLevel.CANON.value, has_conflict=True,
        brain_id="home",
    )
    b = Memory(
        type=MemoryType.PATTERN.value,
        title="Webhook handlers may assume at-most-once delivery",
        content="A rule about webhook delivery semantics.",
        tags=["webhook", "delivery"], confidence_score=0.7,
        maturity=MaturityLevel.CANON.value, has_conflict=True,
        brain_id="work",
    )
    session.add_all([a, b])
    session.flush()
    session.add(
        MemoryConnection(
            source_id=a.id, target_id=b.id,
            relationship_type="contradicts", strength=0.9,
        )
    )
    session.commit()

    monkeypatch.setenv("MEMEE_BRAIN", "home")
    brief = smart_briefing(session, task="write a webhook handler")
    assert "disagrees with itself" not in brief, (
        "counterparty from another brain surfaced\n" + brief
    )


# ── budget + kill switch ───────────────────────────────────────────────


def test_conscience_caps_its_bullets(session):
    for n in range(6):
        _failing(
            session,
            f"Webhook retry strategy variant {n} for delivery timeouts",
            f"Webhook retry variant {n} duplicated payments in production.",
            ["webhook", "retry"],
            inval=5 + n,
        )

    brief = smart_briefing(session, task="add webhook retry on timeout")
    assert brief.count("You tried") <= CONSCIENCE_MAX_BULLETS, brief
    assert brief.count("You tried") >= 1, brief


def test_conscience_respects_the_token_budget(session):
    for n in range(6):
        _failing(
            session,
            f"Webhook retry strategy variant {n} for delivery timeouts",
            f"Webhook retry variant {n} duplicated payments in production.",
            ["webhook", "retry"],
            inval=5 + n,
        )

    for budget in (80, 150, 400, 1200):
        brief = smart_briefing(
            session, task="add webhook retry on timeout", token_budget=budget
        )
        assert _count_tokens(brief) <= budget, (
            f"budget {budget} overrun: {_count_tokens(brief)}\n{brief}"
        )


def test_empty_task_keeps_the_conscience_silent(session):
    _failing(
        session,
        "Retry the webhook delivery three times on timeout",
        "Retrying a webhook on timeout duplicated payments.",
        ["webhook", "retry"],
    )
    brief = smart_briefing(session, task="")
    assert CONSCIENCE_HEADER not in brief, brief


@pytest.mark.parametrize("var", ["MEMEE_NO_CONSCIENCE", "MEMEE_QUIET"])
def test_kill_switch_silences_the_conscience(session, monkeypatch, var):
    _failing(
        session,
        "Retry the webhook delivery three times on timeout",
        "Retrying a webhook on timeout duplicated payments.",
        ["webhook", "retry"],
    )
    monkeypatch.setenv(var, "1")

    brief = smart_briefing(session, task="add webhook retry on timeout")
    assert CONSCIENCE_HEADER not in brief, brief
    assert "You tried" not in brief, brief


# ── compact hook render ────────────────────────────────────────────────


def test_conscience_bullet_survives_the_compact_render(session):
    _failing(
        session,
        "Retry the webhook delivery three times on timeout",
        "Retrying a webhook on timeout duplicated payments.",
        ["webhook", "retry", "payments"],
    )

    raw = smart_briefing(
        session, task="add webhook retry on timeout", token_budget=400
    )
    rendered = _to_compact(raw, budget=400, count_tokens=_count_tokens)

    assert "You tried" in rendered, rendered
    # Headers are stripped by design; the bullet keeps its glyph.
    assert CONSCIENCE_HEADER not in rendered, rendered
    assert "⚠" in rendered, rendered
