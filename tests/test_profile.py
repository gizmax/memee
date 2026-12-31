"""F2 personal layer — the editable user profile.

A ``ProfileFact`` is a named, user-owned fact ("call me Tom", "prefer Czech"),
keyed by a unique ``topic`` per brain. Not a Memory: no confidence, no
maturity, upsert-by-topic. Pinned facts reach every briefing. Coverage:

  * ``set_fact`` / ``get_profile`` / ``remove_fact`` round-trip;
  * ``set_fact`` upserts by topic and preserves the pin unless told otherwise;
  * the hard blocklist is rejected, ordinary PII is kept (it is profile data);
  * profile facts are brain-scoped;
  * ``pinned_facts`` / ``pinned_block`` surface the injected facts;
  * a pinned fact reaches the ``get_briefing`` MCP tool's "About you" block.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from memee.engine.profile import (
    audit_duplicate_facts,
    dedupe_profile_facts,
    find_near_duplicate_fact,
    get_fact,
    get_profile,
    pinned_block,
    pinned_facts,
    remove_fact,
    set_fact,
)
from memee.storage.audit import ACTION_PROFILE_REMOVE, ACTION_PROFILE_SET
from memee.storage.models import AuditEvent, ProfileFact


def _run(coro):
    return asyncio.run(coro)


def _inject_session(monkeypatch, session):
    import memee.mcp_server as mod

    monkeypatch.setattr(mod, "_get_session", lambda: session)


# ── set / get / remove ─────────────────────────────────────────────────────


def test_set_and_get(session):
    set_fact(session, "name", "Call me Tom")
    fact = get_fact(session, "name")
    assert fact is not None
    assert fact.content == "Call me Tom"
    assert fact.pinned is False


def test_set_requires_topic_and_content(session):
    with pytest.raises(ValueError):
        set_fact(session, "", "x")
    with pytest.raises(ValueError):
        set_fact(session, "topic", "")


def test_upsert_by_topic_overwrites(session):
    set_fact(session, "name", "Tom")
    set_fact(session, "name", "Tomas")
    assert get_fact(session, "name").content == "Tomas"
    assert session.query(ProfileFact).count() == 1


def test_upsert_preserves_pin_unless_told(session):
    set_fact(session, "name", "Tom", pinned=True)
    set_fact(session, "name", "Tomas")  # pinned=None → keep pin
    assert get_fact(session, "name").pinned is True
    set_fact(session, "name", "Tommy", pinned=False)  # explicit unpin
    assert get_fact(session, "name").pinned is False


def test_get_profile_pinned_first(session):
    set_fact(session, "stack", "Python")
    set_fact(session, "name", "Tom", pinned=True)
    topics = [f.topic for f in get_profile(session)]
    assert topics[0] == "name"  # pinned float to the top


def test_remove_fact(session):
    set_fact(session, "name", "Tom")
    assert remove_fact(session, "name") is True
    assert get_fact(session, "name") is None
    assert remove_fact(session, "name") is False  # already gone


# ── privacy ────────────────────────────────────────────────────────────────


def test_hard_blocklist_rejected(session):
    with pytest.raises(ValueError):
        set_fact(session, "creds", "api key sk-abcdefghijklmnopqrstuvwxyz0123")


def test_ordinary_pii_is_kept(session):
    """A profile is where 'my email is X' legitimately lives."""
    set_fact(session, "email", "reach me at tom@example.com")
    assert "tom@example.com" in get_fact(session, "email").content


def test_writes_audit_events(session):
    set_fact(session, "name", "Tom")
    remove_fact(session, "name")
    actions = {
        e.action
        for e in session.query(AuditEvent).all()
    }
    assert ACTION_PROFILE_SET in actions
    assert ACTION_PROFILE_REMOVE in actions


# ── brain scoping ─────────────────────────────────────────────────────────


def test_profile_is_brain_scoped(session, monkeypatch):
    from memee.storage.brains import ensure_brain

    monkeypatch.setenv("MEMEE_BRAIN", "work")
    ensure_brain(session, "work")
    session.commit()
    set_fact(session, "role", "engineer")
    assert {f.topic for f in get_profile(session)} == {"role"}

    monkeypatch.delenv("MEMEE_BRAIN", raising=False)
    assert get_fact(session, "role") is None
    # Same topic name lives independently in the default brain.
    set_fact(session, "role", "cook")
    assert get_fact(session, "role").content == "cook"


# ── pinned facts + briefing block ─────────────────────────────────────────


def test_pinned_facts_only(session):
    set_fact(session, "name", "Tom", pinned=True)
    set_fact(session, "stack", "Python")  # not pinned
    pins = {f.topic for f in pinned_facts(session)}
    assert pins == {"name"}


def test_pinned_block_renders(session):
    set_fact(session, "name", "Call me Tom", pinned=True)
    set_fact(session, "language", "Prefer Czech", pinned=True)
    block = pinned_block(session)
    assert block.startswith("About you:")
    assert "name: Call me Tom" in block
    assert "language: Prefer Czech" in block


def test_pinned_block_empty_when_nothing_pinned(session):
    set_fact(session, "stack", "Python")
    assert pinned_block(session) == ""


def test_pinned_block_silenced_by_env(session, monkeypatch):
    set_fact(session, "name", "Tom", pinned=True)
    monkeypatch.setenv("MEMEE_NO_PROFILE", "1")
    assert pinned_block(session) == ""


# ── MCP tools ─────────────────────────────────────────────────────────────


def test_mcp_profile_set_and_get(session, monkeypatch):
    from memee.mcp_server import profile_get, profile_set

    _inject_session(monkeypatch, session)
    out = json.loads(_run(profile_set(topic="name", content="Tom", pinned=True)))
    assert out["status"] == "set"
    assert out["fact"]["pinned"] is True

    got = json.loads(_run(profile_get()))
    assert got["count"] == 1
    assert got["facts"][0]["topic"] == "name"


def test_mcp_profile_set_hard_block(session, monkeypatch):
    from memee.mcp_server import profile_set

    _inject_session(monkeypatch, session)
    out = json.loads(_run(profile_set(
        topic="creds", content="sk-abcdefghijklmnopqrstuvwxyz0123",
    )))
    assert out["status"] == "hard_blocked"


def test_pinned_fact_reaches_briefing(session, monkeypatch):
    """The chosen mechanism: get_briefing prepends the pinned 'About you' block."""
    from memee.mcp_server import get_briefing

    _inject_session(monkeypatch, session)
    set_fact(session, "name", "Call me Tom", pinned=True)

    briefing = _run(get_briefing(task="write tests"))
    assert "About you:" in briefing
    assert "name: Call me Tom" in briefing


def test_unpinned_fact_absent_from_briefing(session, monkeypatch):
    from memee.mcp_server import get_briefing

    _inject_session(monkeypatch, session)
    set_fact(session, "secret_hobby", "collects stamps")  # not pinned
    briefing = _run(get_briefing(task="write tests"))
    assert "collects stamps" not in briefing


def test_set_fact_refused_on_pro_personal_off(session, monkeypatch):
    """F4: profile facts are personal — refused on a Pro brain with the personal
    realm disabled, and never rendered into the shared briefing (loop iter 8)."""
    monkeypatch.setenv("MEMEE_EDITION", "pro")
    with pytest.raises(ValueError):
        set_fact(session, "spouse", "my wife's name is Jana")
    assert session.query(ProfileFact).count() == 0


def test_pinned_block_empty_on_pro_personal_off(session, monkeypatch):
    """Even a pre-existing pinned personal fact must not reach the briefing when
    the personal realm is disabled org-wide."""
    # Seed a pinned fact under the personal edition, then flip to Pro.
    monkeypatch.delenv("MEMEE_EDITION", raising=False)
    set_fact(session, "spouse", "my wife's name is Jana", pinned=True)
    assert "Jana" in pinned_block(session)

    monkeypatch.setenv("MEMEE_EDITION", "pro")
    assert pinned_block(session) == ""


# ── Near-duplicate content: write-time detection + repair ──────────────────
#
# Live-DB finding: three topics — ``agent_cost_preference`` /
# ``subagent_cost_preference`` / ``coding_subagent_cost`` — all held the same
# "prefer a cheaper subagent model" fact, and ``local_ai_delegation`` /
# ``local_model_delegation`` held the same runbook. ``set_fact`` keyed
# strictly on exact topic string, so nothing ever noticed. All tests fake the
# embedding model via monkeypatch for determinism; a couple exercise the
# lexical (SequenceMatcher) fallback explicitly.


def _fake_embeddings(monkeypatch, vectors: dict[str, list[float]]):
    def fake_embed(text):
        return list(vectors.get(text, []))

    def fake_cosine(a, b):
        if not a or not b or len(a) != len(b):
            return 0.0
        return sum(x * y for x, y in zip(a, b))

    monkeypatch.setattr("memee.engine.embeddings.embed_document", fake_embed)
    monkeypatch.setattr("memee.engine.embeddings.cosine_similarity", fake_cosine)


class TestFindNearDuplicateFact:

    def test_semantic_match_above_threshold(self, session, monkeypatch):
        existing_content = "Prefer a cheaper model for delegated subagent work."
        new_content = "Use a cheaper subagent model for bounded implementation tasks."
        _fake_embeddings(monkeypatch, {
            existing_content: [1.0, 0.0, 0.0],
            new_content: [0.99, 0.05, 0.0],
        })
        set_fact(session, "agent_cost_preference", existing_content)

        dup, score, method = find_near_duplicate_fact(session, new_content)
        assert dup is not None
        assert dup.topic == "agent_cost_preference"
        assert method == "semantic"
        assert score > 0.9

    def test_below_threshold_no_match(self, session, monkeypatch):
        existing_content = "Unrelated fact about hardware inventory."
        new_content = "Totally different fact about a delegation preference."
        _fake_embeddings(monkeypatch, {
            existing_content: [1.0, 0.0, 0.0],
            new_content: [0.5, 0.866, 0.0],  # cosine 0.5
        })
        set_fact(session, "local_ai_hardware", existing_content)

        dup, score, method = find_near_duplicate_fact(session, new_content)
        assert dup is None

    def test_excludes_the_given_topic(self, session, monkeypatch):
        """A self-update (same topic) must not be treated as a cross-topic
        near-duplicate of itself."""
        content = "Some fact content, long enough to be meaningful."
        _fake_embeddings(monkeypatch, {content: [1.0, 0.0, 0.0]})
        set_fact(session, "self_topic", content)

        dup, _, _ = find_near_duplicate_fact(
            session, content, exclude_topic="self_topic",
        )
        assert dup is None

    def test_lexical_fallback_when_embeddings_unavailable(self, session, monkeypatch):
        """Model unavailable (embed_document → []) falls back to
        SequenceMatcher on normalised content instead of silently finding
        nothing forever."""
        monkeypatch.setattr(
            "memee.engine.embeddings.embed_document", lambda text: []
        )
        existing_content = (
            "Tomas chce delegovat ohranicene ukoly levnejsim modelum pro "
            "bezne implementacni prace a audity."
        )
        set_fact(session, "local_ai_delegation", existing_content)

        # Near-identical wording (a couple of words changed) — SequenceMatcher
        # on normalised content should still clear the lexical threshold.
        new_content = (
            "Tomas chce delegovat ohranicene ukoly levnejsim modelum pro "
            "bezne implementacni prace a testy."
        )
        dup, score, method = find_near_duplicate_fact(session, new_content)
        assert dup is not None
        assert dup.topic == "local_ai_delegation"
        assert method == "lexical"

    def test_lexical_fallback_rejects_genuinely_different_content(self, session, monkeypatch):
        monkeypatch.setattr(
            "memee.engine.embeddings.embed_document", lambda text: []
        )
        set_fact(session, "role", "CEO")
        dup, _, _ = find_near_duplicate_fact(
            session, "The company is called Brightside.co and does marketing consulting."
        )
        assert dup is None


class TestSetFactDedupesIntoExistingTopic:

    def test_new_topic_with_duplicate_content_updates_existing_fact(
        self, session, monkeypatch
    ):
        existing_content = "Prefer gpt-5.6-luna for bounded subagent implementations."
        new_content = "Prefer gpt-5.6-luna for bounded subagent work and audits."
        _fake_embeddings(monkeypatch, {
            existing_content: [1.0, 0.0, 0.0],
            new_content: [0.995, 0.1, 0.0],
        })
        set_fact(session, "agent_cost_preference", existing_content)

        fact = set_fact(session, "subagent_cost_preference", new_content)

        # No new topic was created — the OLDER topic was updated in place.
        assert fact.topic == "agent_cost_preference"
        assert fact.content == new_content
        assert get_fact(session, "subagent_cost_preference") is None
        assert len(get_profile(session)) == 1
        # Transient hint for the CLI/MCP caller.
        assert fact._memee_deduped_from_topic == "subagent_cost_preference"
        assert fact._memee_dedup_method == "semantic"

    def test_genuinely_new_topic_is_not_deduped(self, session, monkeypatch):
        _fake_embeddings(monkeypatch, {
            "CEO": [1.0, 0.0, 0.0],
            "Brightside.co": [0.0, 1.0, 0.0],  # orthogonal — cosine 0
        })
        set_fact(session, "role", "CEO")
        fact = set_fact(session, "company", "Brightside.co")
        assert fact.topic == "company"
        assert len(get_profile(session)) == 2

    def test_exact_topic_match_updates_without_dedup_scan(self, session, monkeypatch):
        """Updating the SAME topic again is the normal upsert path — it must
        not even consult the near-duplicate scan."""
        called = {"n": 0}

        def fake_embed(text):
            called["n"] += 1
            return [1.0, 0.0, 0.0]

        monkeypatch.setattr("memee.engine.embeddings.embed_document", fake_embed)
        set_fact(session, "role", "CEO")
        called["n"] = 0  # reset after the first (new-topic) call
        fact = set_fact(session, "role", "Chief Executive Officer")
        assert fact.topic == "role"
        assert fact.content == "Chief Executive Officer"
        assert called["n"] == 0


class TestDedupeProfileFacts:

    def test_audit_finds_the_live_db_shape(self, session, monkeypatch):
        from datetime import datetime, timedelta, timezone

        _fake_embeddings(monkeypatch, {
            "c1": [1.0, 0.0, 0.0], "c2": [0.99, 0.1, 0.0], "c3": [0.98, 0.15, 0.0],
        })

        now = datetime.now(timezone.utc)
        # Bypass set_fact's own dedup (we want three real rows to audit),
        # with explicit created_at so the "keep the older one" tie-break is
        # deterministic regardless of wall-clock resolution.
        session.add(ProfileFact(
            topic="agent_cost_preference", content="c1", created_at=now - timedelta(hours=2),
        ))
        session.add(ProfileFact(
            topic="subagent_cost_preference", content="c2", created_at=now - timedelta(hours=1),
        ))
        session.add(ProfileFact(
            topic="coding_subagent_cost", content="c3", created_at=now,
        ))
        session.commit()

        findings = audit_duplicate_facts(session)
        # All three collapse pairwise above threshold; each fact claimed once.
        assert len(findings) == 2
        dropped = {f["drop_topic"] for f in findings}
        assert dropped == {"subagent_cost_preference", "coding_subagent_cost"}
        assert all(f["keep_topic"] == "agent_cost_preference" for f in findings)

    def test_dry_run_does_not_modify(self, session, monkeypatch):
        _fake_embeddings(monkeypatch, {"c1": [1.0, 0.0, 0.0], "c2": [0.995, 0.1, 0.0]})
        session.add(ProfileFact(topic="t1", content="c1"))
        session.add(ProfileFact(topic="t2", content="c2"))
        session.commit()

        stats = dedupe_profile_facts(session, dry_run=True)
        assert stats["found"] == 1
        assert stats["merged"] == 0
        assert len(get_profile(session)) == 2

    def test_apply_consolidates_and_preserves_pin(self, session, monkeypatch):
        from datetime import datetime, timedelta, timezone

        _fake_embeddings(monkeypatch, {"c1": [1.0, 0.0, 0.0], "c2": [0.995, 0.1, 0.0]})
        now = datetime.now(timezone.utc)
        older = ProfileFact(
            topic="t1", content="c1", pinned=False, created_at=now - timedelta(hours=1),
        )
        newer = ProfileFact(topic="t2", content="c2", pinned=True, created_at=now)
        session.add_all([older, newer])
        session.commit()

        stats = dedupe_profile_facts(session, dry_run=False)
        assert stats["merged"] == 1
        remaining = get_profile(session)
        assert len(remaining) == 1
        assert remaining[0].topic == "t1"
        # The pinned status of the dropped fact survives onto the keeper.
        assert remaining[0].pinned is True

    def test_no_false_positives_across_distinct_topics(self, session, monkeypatch):
        _fake_embeddings(monkeypatch, {
            "role": [1.0, 0.0, 0.0], "company": [0.0, 1.0, 0.0],
        })
        session.add(ProfileFact(topic="role", content="role"))
        session.add(ProfileFact(topic="company", content="company"))
        session.commit()
        assert audit_duplicate_facts(session) == []
