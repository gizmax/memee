"""Wave 4 content-quality + review-finding regressions (plan 4.2–4.6, #6–#8)."""

from __future__ import annotations

import json


from memee.storage.models import Memory, MemoryConnection, MemoryType, MaturityLevel


def _add(session, **kw) -> Memory:
    from memee.engine.tag_index import sync_memory_tags

    m = Memory(**kw)
    session.add(m)
    session.flush()
    sync_memory_tags(session, m)
    session.commit()
    return m


# ── #6 — stopword-title dedup no longer blind ───────────────────────────────


def test_find_duplicate_matches_stopword_title(session):
    from memee.engine.quality_gate import _find_duplicate, _normalize_title

    title = "no, never do it"
    assert _normalize_title(title) == ""  # the pathological case
    first = _add(
        session, type=MemoryType.ANTI_PATTERN.value, title=title,
        content="body of the mined correction", tags=["python"],
    )
    dup, sim = _find_duplicate(
        session, title, "body of the mined correction",
        memory_type=MemoryType.ANTI_PATTERN.value, tags=["python"],
    )
    assert dup is not None and dup.id == first.id
    assert sim == 1.0


def test_run_quality_gate_merges_identical_stopword_titles(session):
    from memee.engine.quality_gate import run_quality_gate

    title = "no, never do it"
    _add(
        session, type=MemoryType.ANTI_PATTERN.value, title=title,
        content="same body of the correction", tags=["python"],
    )
    res = run_quality_gate(
        session, title, "same body of the correction", ["python"],
        memory_type=MemoryType.ANTI_PATTERN.value, source="llm",
    )
    assert res.merged is True and res.accepted is False


def test_title_deduper_collapses_stopword_titles():
    from memee.engine.router import _TitleDeduper

    class _M:
        def __init__(self, t):
            self.title = t

    d = _TitleDeduper()
    assert d.accept(_M("no, never do it")) is True
    assert d.accept(_M("no, never do it")) is False   # exact raw-key dup
    assert d.accept(_M("no, always ship it")) is True  # different raw key


# ── #7 — extraction is bounded ──────────────────────────────────────────────


def test_extract_candidates_caps_at_max(monkeypatch):
    from memee.engine import transcript as tr

    turns = []
    for i in range(200):
        turns.append(tr.Turn(role="user", text=f"no, that's wrong about thing{i}", index=i))
        turns.append(tr.Turn(role="assistant", text=f"fixed thing{i}", index=i))
    cands = tr.extract_candidates(turns, project="proj")
    assert len(cands) <= tr.MAX_CANDIDATES


def test_usable_title_rejects_wordless():
    from memee.engine.transcript import _usable_title

    assert _usable_title("----------- >>>>>>>>> !!!!!!!!!") is False
    assert _usable_title("short") is False               # < 10 chars
    assert _usable_title("a real correction title") is True
    assert _usable_title("no, never do it") is True      # stopwords still ok


def test_tail_read_for_oversized_transcript(tmp_path, monkeypatch):
    from memee.engine import transcript as tr

    monkeypatch.setenv("MEMEE_MAX_TRANSCRIPT_BYTES", "2000")
    p = tmp_path / "big.jsonl"
    lines = []
    # A large early block, then a clear final user/assistant pair.
    for i in range(500):
        lines.append(json.dumps({"type": "user", "message": {"role": "user",
                     "content": "padding " * 10 + str(i)}}))
    lines.append(json.dumps({"type": "assistant", "message": {"role": "assistant",
                 "content": "TAIL_MARKER final answer"}}))
    p.write_text("\n".join(lines), encoding="utf-8")
    assert p.stat().st_size > 2000
    turns = tr.parse_transcript(p)
    # Only the tail survived; the early padding turns were not all read.
    assert len(turns) < 500
    assert any("TAIL_MARKER" in t.text for t in turns)


# ── #8 — redaction at ingest ────────────────────────────────────────────────


SECRET = "sk-" + "a" * 40


def test_write_context_redacts_secret(session):
    from memee.engine.context_store import write_context

    blob = write_context(
        session, "handoff with a leaked key",
        f"the token is {SECRET} keep going", project="/tmp/p1",
    )
    assert SECRET not in blob.content
    assert "[REDACTED]" in blob.content


def test_record_candidate_redacts_secret(session):
    from memee.engine import transcript as tr

    cand = tr.Candidate(
        kind="memory",
        title="never commit the api key to the repo",
        content=f"the leaked key was {SECRET} and it must be rotated",
        heuristic="correction",
        memory_type="anti_pattern",
        tags=["security"],
    )
    verdict = tr.record_candidate(session, cand, project="/tmp/p1")
    assert verdict["status"] == "recorded"
    m = session.get(Memory, verdict["memory_id"])
    assert SECRET not in m.content
    assert "[REDACTED]" in m.content


# ── 4.2 — write-time contradiction ──────────────────────────────────────────


def test_flag_contradictions_lexical_fallback(session):
    from memee.engine.quality_gate import flag_contradictions

    _add(
        session, type=MemoryType.PATTERN.value,
        title="Always use timeout on http requests",
        content="Set a timeout so requests never hang.",
        tags=["api"], maturity=MaturityLevel.VALIDATED.value,
    )
    contra = _add(
        session, type=MemoryType.ANTI_PATTERN.value,
        title="Never use timeout on http requests",
        content="Timeouts drop slow-but-valid responses.",
        tags=["api"], maturity=MaturityLevel.HYPOTHESIS.value,
    )
    # No scorer → lexical negation fallback (HF model offline in tests).
    res = flag_contradictions(session, contra, scorer=None)
    assert res["flagged"] is True
    assert res["method"] == "lexical"
    session.refresh(contra)
    assert contra.has_conflict is True
    edge = (
        session.query(MemoryConnection)
        .filter(MemoryConnection.relationship_type == "contradicts")
        .first()
    )
    assert edge is not None


def test_flag_contradictions_no_false_positive_on_agreement(session):
    from memee.engine.quality_gate import flag_contradictions

    _add(
        session, type=MemoryType.PATTERN.value,
        title="Always use timeout on http requests",
        content="Set a timeout.", tags=["api"],
        maturity=MaturityLevel.VALIDATED.value,
    )
    agree = _add(
        session, type=MemoryType.PATTERN.value,
        title="Always set timeout on http requests",
        content="Same advice, same polarity.", tags=["api"],
        maturity=MaturityLevel.HYPOTHESIS.value,
    )
    res = flag_contradictions(session, agree, scorer=None)
    assert res["flagged"] is False


# ── 4.3 — semantic auto-routing merge ───────────────────────────────────────


def test_merge_appends_structured_section_when_similar(session, monkeypatch):
    from memee.engine import quality_gate as qg

    existing = _add(
        session, type=MemoryType.PATTERN.value,
        title="Connection pooling for the database",
        content="Original guidance about pool sizing.", tags=["database"],
    )
    monkeypatch.setattr(qg, "_semantic_similarity", lambda e, c: 0.92)
    qg.merge_duplicate(
        session, existing, "New nuance about pool timeouts.",
        new_title="Pool timeout nuance", similarity=0.9,
    )
    session.refresh(existing)
    assert "## Pool timeout nuance" in existing.content
    assert "Also:" not in existing.content


def test_merge_falls_back_to_also_without_embeddings(session, monkeypatch):
    from memee.engine import quality_gate as qg

    existing = _add(
        session, type=MemoryType.PATTERN.value,
        title="Connection pooling for the database",
        content="Original guidance.", tags=["database"],
    )
    monkeypatch.setattr(qg, "_semantic_similarity", lambda e, c: None)
    qg.merge_duplicate(
        session, existing, "Extra note.", new_title="Note", similarity=0.9,
    )
    session.refresh(existing)
    assert "Also: Extra note." in existing.content


# ── 4.5 — size discipline + auto-split ──────────────────────────────────────


def test_split_oversized_memory_into_part_of_children(session, monkeypatch):
    from memee.engine.dream import _split_oversized_memories

    monkeypatch.setenv("MEMEE_MAX_CONTENT_BYTES", "200")
    body = (
        "# First heading\n" + ("alpha " * 40) + "\n\n"
        "# Second heading\n" + ("beta " * 40) + "\n\n"
        "# Third heading\n" + ("gamma " * 40)
    )
    parent = _add(
        session, type=MemoryType.LESSON.value,
        title="A very large grown lesson", content=body, tags=["python"],
    )
    stats = _split_oversized_memories(session)
    session.commit()
    assert stats["split"] == 1

    children = (
        session.query(MemoryConnection)
        .filter(
            MemoryConnection.source_id == parent.id,
            MemoryConnection.relationship_type == "part_of",
        )
        .all()
    )
    assert len(children) >= 2
    # Findability both ways: parent → children (above) and child → parent.
    child_id = children[0].target_id
    back = (
        session.query(MemoryConnection)
        .filter(
            MemoryConnection.target_id == child_id,
            MemoryConnection.relationship_type == "part_of",
        )
        .first()
    )
    assert back is not None and back.source_id == parent.id
    session.refresh(parent)
    assert parent.content.lstrip().startswith("Split into")


def test_split_packs_many_small_headings_no_tiny_fragments(session, monkeypatch):
    """A memory with many short headings must pack into a few substantial
    children, not one near-empty fragment per heading (the Contoso-background
    bug: 12 headings → 12 parts, several a few bytes each)."""
    from memee.engine.dream import _split_oversized_memories

    monkeypatch.setenv("MEMEE_MAX_CONTENT_BYTES", "400")
    # 12 short headings, each body ~60 bytes → ~900 bytes total, > cap.
    body = "\n\n".join(f"# H{i}\n" + ("x" * 55) for i in range(12))
    parent = _add(
        session, type=MemoryType.LESSON.value,
        title="Many small headings memory", content=body, tags=["python"],
    )
    _split_oversized_memories(session)
    session.commit()

    children = (
        session.query(Memory)
        .join(MemoryConnection, MemoryConnection.target_id == Memory.id)
        .filter(
            MemoryConnection.source_id == parent.id,
            MemoryConnection.relationship_type == "part_of",
        )
        .all()
    )
    # ~900 bytes / 400 cap → 3 children, far fewer than 12 headings.
    assert 2 <= len(children) <= 4
    # No near-empty fragment survived the packing.
    assert all(len((c.content or "").encode("utf-8")) >= 50 for c in children)


# ── Quality: honest scoring + refine pass ───────────────────────────────────


def test_theme_dump_scores_below_real_knowledge():
    """A long, well-tagged frequency tally must not score like real knowledge."""
    from memee.engine.quality_gate import _assess_quality

    dump = (
        'Consolidated topic "Contoso" — recurring across 89 conversations.\n\n'
        "Recurring themes:\n"
        "- brand (×14)\n- contoso (×14)\n- ceps (×7)\n- voice (×4)\n"
        "- versus (×4)\n- beauty (×3)\n- launch (×3)"
    )
    good = (
        "Decision: chose magenta over navy for the Contoso 360 launch because "
        "salience testing won when the audience skewed younger. Always brief "
        "the PR agency two weeks before launch to avoid last-minute leaks."
    )
    q_dump = _assess_quality("Contoso — notes", dump, ["import", "consolidated"])
    q_good = _assess_quality("Contoso 360 launch colour decision", good,
                             ["contoso", "brand"])
    assert q_dump <= 2.5
    assert q_good >= 4.5
    assert q_good - q_dump >= 1.5


def test_refine_quality_rescores_and_flags(session):
    from memee.engine.dream import _refine_quality, NEEDS_REVIEW_TAG

    dump = "themes:\n- a (×9)\n- b (×8)\n- c (×7)\n- d (×6)\n- e (×5)"
    weak = _add(
        session, type=MemoryType.LESSON.value,
        title="Topic — notes", content=dump, tags=["import", "consolidated"],
    )
    strong = _add(
        session, type=MemoryType.LESSON.value,
        title="Always set a timeout on outbound HTTP calls",
        content=("Always set a timeout because a hung dependency otherwise "
                 "exhausts the connection pool during an incident."),
        tags=["python", "http"],
    )

    stats = _refine_quality(session)
    session.commit()

    session.refresh(weak)
    session.refresh(strong)
    assert NEEDS_REVIEW_TAG in (weak.tags or [])       # word-bag flagged
    assert NEEDS_REVIEW_TAG not in (strong.tags or []) # real knowledge left alone
    assert stats["flagged"] >= 1

    # Idempotent + reversible: giving the weak memory real content clears it.
    weak.content = ("Always brief the agency before launch because a late "
                    "brief leaks the campaign; do it two weeks ahead.")
    weak.tags = [t for t in (weak.tags or [])]  # keep the flag for now
    session.commit()
    _refine_quality(session)
    session.commit()
    session.refresh(weak)
    assert NEEDS_REVIEW_TAG not in (weak.tags or [])   # recovered → unflagged


# ── 4.x — failure-driven revision ───────────────────────────────────────────


def test_failure_driven_revision_degrades_and_banners(session):
    from memee.engine.dream import _failure_driven_revision, _FAILURE_BANNER

    m = _add(
        session, type=MemoryType.LESSON.value,
        title="A lesson that keeps failing in practice",
        content="Do the thing this way.", tags=["python"],
        maturity=MaturityLevel.VALIDATED.value,
        validation_count=1, invalidation_count=4,
    )
    stats = _failure_driven_revision(session)
    session.commit()
    assert stats["revised"] == 1
    session.refresh(m)
    assert m.content.startswith(_FAILURE_BANNER)
    assert m.maturity == MaturityLevel.TESTED.value

    # Idempotent — a second run does not stack banners or degrade further.
    stats2 = _failure_driven_revision(session)
    assert stats2["revised"] == 0


# ── 4.6 — export ────────────────────────────────────────────────────────────


def test_export_markdown_and_csv_carry_agent_and_links(session):
    from memee.engine.export import export_csv, export_markdown

    a = _add(
        session, type=MemoryType.PATTERN.value, title="Pattern A memory",
        content="content a", tags=["python"], source_agent="claude-code",
    )
    b = _add(
        session, type=MemoryType.ANTI_PATTERN.value, title="Anti pattern B",
        content="content b", tags=["python"], source_agent="gpt-4",
    )
    session.add(MemoryConnection(
        source_id=a.id, target_id=b.id, relationship_type="contradicts",
        strength=0.6,
    ))
    session.commit()

    md = export_markdown(session)
    assert "source_agent: claude-code" in md
    assert "updated_at:" in md
    assert "contradicts ->" in md

    csv_out = export_csv(session)
    lines = csv_out.splitlines()
    assert lines[0].startswith("id,type,maturity,title")
    assert any("claude-code" in ln for ln in lines[1:])
    assert any("contradicts" in ln for ln in lines[1:])


# ── Usage decay: surfaced-but-passed-over memories drift down ────────────────


def test_soft_invalidate_lowers_confidence():
    from memee.engine.confidence import soft_invalidate, soft_validate

    down = soft_invalidate(_mkmem_conf(0.6))
    up = soft_validate(_mkmem_conf(0.6))
    assert down < 0.6         # β bumped → mean drops below the start
    assert down < up          # and it's the mirror of validate (which raises)


def _mkmem_conf(conf):
    return Memory(
        type=MemoryType.PATTERN.value, title="A memory to move",
        content="body with enough length to be real content here",
        tags=["x"], confidence_score=conf, maturity=MaturityLevel.TESTED.value,
    )


def test_decay_passed_over_demotes_only_the_ignored(session, monkeypatch):
    """A memory surfaced but passed over ≥3× (and never chosen) drifts down;
    the chosen one and a memory with no pass-over evidence are untouched."""
    monkeypatch.setenv("MEMEE_TELEMETRY", "1")
    from memee.engine.dream import _decay_passed_over
    from memee.engine.telemetry import mark_event_accepted, record_search_event

    chosen = _add(session, type=MemoryType.PATTERN.value, title="Chosen alpha",
                  content="alpha body long enough", tags=["a"],
                  confidence_score=0.6, maturity=MaturityLevel.TESTED.value)
    ignored = _add(session, type=MemoryType.PATTERN.value, title="Ignored beta",
                   content="beta body long enough", tags=["a"],
                   confidence_score=0.6, maturity=MaturityLevel.TESTED.value)
    idle = _add(session, type=MemoryType.PATTERN.value, title="Idle gamma",
                content="gamma body long enough", tags=["a"],
                confidence_score=0.6, maturity=MaturityLevel.TESTED.value)
    ignored_before = ignored.confidence_score
    idle_before = idle.confidence_score

    for _ in range(3):
        eid = record_search_event(session, "q",
                                  [{"memory": chosen}, {"memory": ignored}], 3.0)
        mark_event_accepted(session, eid, chosen.id, position=0)

    stats = _decay_passed_over(session)
    session.commit()

    assert stats["decayed"] == 1
    assert session.get(Memory, ignored.id).confidence_score < ignored_before
    assert session.get(Memory, idle.id).confidence_score == idle_before  # no signal
    # The chosen one was soft-validated by acceptance, not decayed.
    assert session.get(Memory, chosen.id).confidence_score >= 0.6


def test_decay_spares_canon(session, monkeypatch):
    monkeypatch.setenv("MEMEE_TELEMETRY", "1")
    from memee.engine.dream import _decay_passed_over
    from memee.engine.telemetry import mark_event_accepted, record_search_event

    chosen = _add(session, type=MemoryType.PATTERN.value, title="Chosen one",
                  content="body long enough here", tags=["a"],
                  confidence_score=0.6, maturity=MaturityLevel.TESTED.value)
    canon = _add(session, type=MemoryType.PATTERN.value, title="Proven canon",
                 content="body long enough here", tags=["a"],
                 confidence_score=0.9, maturity=MaturityLevel.CANON.value)
    canon_before = canon.confidence_score
    for _ in range(3):
        eid = record_search_event(session, "q",
                                  [{"memory": chosen}, {"memory": canon}], 3.0)
        mark_event_accepted(session, eid, chosen.id, position=0)
    _decay_passed_over(session)
    session.commit()
    assert session.get(Memory, canon.id).confidence_score == canon_before
