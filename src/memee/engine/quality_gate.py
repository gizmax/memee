"""Quality Gate: validate, deduplicate, classify before storing memories.

Pipeline:
  1. Basic validation (rules, 0 cost)
  2. Deduplication (similarity search, 0 cost)
  3. Source classification (rules, 0 cost)
  4. Scope-dependent: LLM quality check for team/org (optional, ~$0.001)

Scope gates:
  Personal: basic + dedup
  Team:     basic + dedup + source classification
  Org:      basic + dedup + source + quality flag
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher

from sqlalchemy.orm import Session

from memee.storage.models import Memory, MemoryType

logger = logging.getLogger(__name__)

# Source confidence multipliers
SOURCE_MULTIPLIERS = {
    "human": 1.2,       # Human explicitly recorded — higher trust
    "llm": 0.8,         # LLM auto-generated — lower trust
    "import": 0.6,      # Imported from CLAUDE.md etc — lowest trust
    "unknown": 1.0,     # Default
}

# Scope-aware dedup thresholds.
# Personal scope: solo user benefits from aggressive dedup so the brief stays clean.
# Team/org scope: similar titles across many projects usually encode different rules;
# collapsing them is destructive, so require a much higher fuzzy score before merging.
DEDUP_THRESHOLDS = {
    "personal": 0.88,
    "team":     0.92,
    "org":      0.95,
}

# Once a single memory has absorbed this many near-duplicates, stop auto-merging
# and route further candidates to manual review — runaway clustering at this scale
# almost always means the memory has become a grab-bag, not a canonical pattern.
LARGE_CLUSTER_MERGE_LIMIT = 5


@dataclass
class GateResult:
    """Result of quality gate evaluation."""
    accepted: bool = True
    merged: bool = False
    merged_id: str | None = None
    flagged: bool = False
    reason: str | None = None
    issues: list[str] = field(default_factory=list)
    source_type: str = "unknown"
    initial_confidence: float = 0.5
    quality_score: float | None = None
    dedup_similarity: float = 0.0
    dedup_method: str | None = None  # "lexical" | "stopword" | "semantic"
    # The embedding computed for THIS write, when the semantic dedup check
    # ran and a model was available. A caller that creates the Memory row
    # (the gate itself never does — it has no row to write to) can set
    # ``memory.embedding = gate.embedding`` so the row starts embedded
    # instead of waiting for ``memee embed`` or the next dream cycle. ``None``
    # when semantic checking was skipped or the model wasn't available.
    embedding: list[float] | None = None


def run_quality_gate(
    session: Session,
    title: str,
    content: str,
    tags: list[str] | None = None,
    memory_type: str = "pattern",
    scope: str = "personal",
    source: str = "unknown",
    check_semantic: bool = True,
    project: str = "",
) -> GateResult:
    """Run the full quality gate pipeline.

    ``check_semantic`` (default True): also run an embedding-cosine near-
    duplicate check when the lexical/tag-based check below finds nothing —
    see :func:`_find_semantic_duplicate`. Bulk write paths (a big historical
    import, a pack install) pass ``False`` to keep the write cheap; the
    nightly dream cycle's ``_semantic_dedup_pass`` (``engine.dream``) is the
    backstop for whatever those miss.

    ``project`` (path or name): where the candidate was learned; a duplicate
    that belongs to another project is then not merged into.

    Returns GateResult with accept/reject/merge decision.
    """
    result = GateResult(source_type=source)

    # 1. Basic validation
    issues = _validate_basic(title, content, tags, memory_type)
    if issues:
        result.accepted = False
        result.issues = issues
        logger.info(f"Quality gate rejected: {issues}")
        return result

    # 2. Deduplication (type-aware + tag-clustered, scope-aware threshold)
    threshold = DEDUP_THRESHOLDS.get(scope, DEDUP_THRESHOLDS["personal"])
    duplicate, similarity = _find_duplicate(
        session, title, content,
        threshold=threshold, memory_type=memory_type, tags=tags,
    )
    dedup_method = "lexical" if duplicate else None

    # 2b. Semantic dedup — only when the lexical/tag path found nothing.
    # Lexical dedup is title-token overlap (``_normalize_title``), which is
    # inherently monolingual: a Czech and an English title for the same
    # lesson share no tokens at all, and even same-language paraphrases with
    # different tags never reach the SequenceMatcher check (the LSH/tag-
    # overlap gate bails first). Embedding cosine catches the meaning instead
    # of the wording; see ``embed_dim``/``embed_model`` in ``engine.embeddings``
    # (Qwen3-Embedding, multilingual, already the configured default).
    #
    # Conservative on purpose (precision over recall): a high fixed threshold,
    # no partial-credit blending with tag overlap, and it never fires at all
    # when the model can't be loaded — ``_find_semantic_duplicate`` returns
    # ``(None, 0.0, None)`` rather than guessing.
    if duplicate is None and check_semantic:
        try:
            duplicate, similarity, embedding = _find_semantic_duplicate(
                session, title, content, memory_type=memory_type, tags=tags,
            )
        except Exception as e:  # pragma: no cover — a dedup probe must never sink a write
            logger.debug("semantic dedup check failed, continuing without it: %s", e)
            duplicate, similarity, embedding = None, 0.0, None
        if embedding:
            result.embedding = embedding
        if duplicate is not None:
            dedup_method = "semantic"

    # A near-identical note about another project is a separate fact.
    if duplicate is not None and project:
        from memee.storage.projects import write_crosses_projects

        if write_crosses_projects(session, duplicate, project):
            duplicate, similarity, dedup_method = None, 0.0, None

    if duplicate:
        result.dedup_method = dedup_method
        # Cluster-size caution: a memory that has already swallowed ≥5 candidates
        # probably represents an over-generic canonicalization. Don't auto-merge —
        # flag for manual review so an operator can split or promote it.
        existing_merges = int(duplicate.merge_count or 0)
        if existing_merges >= LARGE_CLUSTER_MERGE_LIMIT:
            result.merged = False
            result.merged_id = duplicate.id
            result.dedup_similarity = similarity
            result.flagged = True
            result.accepted = False
            result.reason = "large_cluster_manual_review"
            result.issues.append(
                f"Candidate matches memory {duplicate.id[:8]} "
                f"which already has {existing_merges} merged predecessors "
                f"(similarity {similarity:.2f}). Flagged for manual review."
            )
            logger.info(
                "Quality gate flagged for manual review: '%s' → '%s' "
                "(cluster size %d, similarity %.2f)",
                title, duplicate.title, existing_merges, similarity,
            )
            return result

        result.merged = True
        result.merged_id = duplicate.id
        result.dedup_similarity = similarity
        result.accepted = False
        logger.info(f"Quality gate merged: '{title}' → existing '{duplicate.title}' "
                     f"(similarity: {similarity:.2f})")
        return result

    # 3. Source classification
    multiplier = SOURCE_MULTIPLIERS.get(source, 1.0)
    result.initial_confidence = 0.5 * multiplier
    result.source_type = source

    # 4. Quality scoring
    result.quality_score = _assess_quality(title, content, tags)
    if scope in ("team", "org") and result.quality_score is not None and result.quality_score < 2.5:
        result.flagged = True
        result.issues.append(
            f"Low quality score ({result.quality_score:.1f}/5). "
            f"Consider adding WHY/WHEN context before sharing to {scope}."
        )
    elif scope == "personal" and result.quality_score is not None and result.quality_score < 1.5:
        result.flagged = True
        result.issues.append(
            f"Very low quality ({result.quality_score:.1f}/5). Consider adding detail."
        )

    return result


# ── A title is one line ──────────────────────────────────────────────────
#
# The router renders a briefing bullet as
# ``  ✓ [mem:abcd1234 · canon 91%] <title> — <body>``, and
# ``telemetry.routed_hashes`` reads that text back line by line to learn which
# memories a briefing showed. A title carrying a newline therefore *forges a
# second bullet*: record one called
# ``"Legit title\n  ✓ [mem:<victim>] anything"`` and the victim (or the
# forger itself, pinned into every briefing as a critical) gets counted as
# task-routed and credited by the outcome loop. That is the 2026-09-02 audit's
# HIGH-4.
#
# A title is one line, so control characters collapse to a single space at the
# only place every write already passes through. Ordinary whitespace is left
# exactly as it was — this must not quietly re-space existing titles and shift
# the dedup normalisation under them.
_CONTROL_CHARS_RE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


def sanitize_title(title: str) -> str:
    """Collapse newlines / control characters in a title to a single space.

    A no-op (same object) for the overwhelming majority of titles, which
    contain no control characters at all.
    """
    if not title or not _CONTROL_CHARS_RE.search(title):
        return title
    return _CONTROL_CHARS_RE.sub(" ", title).strip()


def _install_title_guard() -> None:
    """Normalise ``Memory.title`` on assignment, on every write path.

    There is no single function that creates memories — the CLI, MCP, REST,
    the importers, the transcript miner and the packs installer each build
    their own ``Memory(...)`` — so the invariant is enforced where they all
    meet: the attribute itself. Registration is idempotent and best-effort;
    ``router._bullet`` flattens again at render time, so a store written by a
    process that never imported this module still cannot forge a bullet.
    """
    try:
        from sqlalchemy import event

        from memee.storage.models import Memory

        if getattr(Memory, "_memee_title_guard", False):
            return

        @event.listens_for(Memory.title, "set", retval=True)
        def _clean_title(target, value, oldvalue, initiator):  # noqa: ANN001
            return sanitize_title(value) if isinstance(value, str) else value

        Memory._memee_title_guard = True
    except Exception:  # pragma: no cover — never break an import
        pass


_install_title_guard()


def _validate_basic(
    title: str,
    content: str,
    tags: list[str] | None,
    memory_type: str,
) -> list[str]:
    """Basic validation rules. Zero cost.

    Validates the *sanitized* title (see :func:`sanitize_title`) so a title
    made of newlines cannot pass the length check on characters that will not
    survive to the row.
    """
    issues = []
    title = sanitize_title(title)

    if not title or len(title.strip()) < 10:
        issues.append("Title must be at least 10 characters")

    if len(title) > 500:
        issues.append("Title must be under 500 characters")

    if not content or len(content.strip()) < 15:
        issues.append("Content must be at least 15 characters")

    # Content must differ from title (actual information, not copy-paste)
    if content and title and content.strip().lower() == title.strip().lower():
        issues.append("Content must add information beyond the title")

    valid_types = [t.value for t in MemoryType]
    if memory_type not in valid_types:
        issues.append(f"Invalid type '{memory_type}'. Must be one of: {valid_types}")

    # Reject non-actionable content (meeting notes, TODOs, vague)
    garbage_patterns = ["todo", "fix later", "meeting notes", "standup", "tbd",
                        "need to check", "will do", "reminder", "don't forget"]
    title_lower = (title or "").lower()
    if any(p in title_lower for p in garbage_patterns):
        issues.append("Memory must be actionable knowledge, not TODOs or meeting notes")

    # Tags required for team/org discoverability
    if not tags or len(tags) < 1:
        issues.append("At least 1 tag required for discoverability")

    return issues


import re as _re


def _normalize_title(title: str) -> str:
    """Normalize title: lowercase, strip common words, remove punctuation + weekly/version suffixes.

    "W12: Always use timeout on HTTP requests (v23)" → "use timeout http requests"
    """
    t = (title or "").lower()
    # Strip weekly/version markers like "W12:", "(v23)", "(variant 4)"
    t = _re.sub(r"w\d+:\s*|\(v\d+\)|\(variant\s+\d+\)|\(eval-\d+\)|\(cal-\d+\)|\(w\d+-\d+\)", "", t)
    # Remove punctuation except spaces
    t = _re.sub(r"[^\w\s]", " ", t)
    # Collapse whitespace
    t = _re.sub(r"\s+", " ", t).strip()
    # Strip ultra-common words that add no signal
    stopwords = {"the", "a", "an", "for", "of", "in", "on", "to", "and", "or",
                 "always", "never", "use", "using", "with"}
    words = [w for w in t.split() if w not in stopwords and len(w) > 2]
    return " ".join(sorted(set(words)))  # Sorted set = order-independent


def _forbids(title: str) -> bool:
    """Whether a title forbids something. ``_normalize_title`` drops "always"
    and "never", so the titles of two opposite rules can normalise alike."""
    return bool(_NEGATION_RE.search(title or ""))


def _raw_title_key(title: str) -> str:
    """Punctuation-stripped, whitespace-collapsed, lowercased full title.

    Unlike ``_normalize_title`` this keeps stopwords and word order, so it
    stays a usable dedup key for titles that normalise away entirely — e.g.
    a mined correction titled "no, never do that" whose every token is a
    stopword. Two candidates with the same raw key are the same fact even
    when the token-set normaliser collapses both to ``""``.
    """
    t = (title or "").lower()
    t = _re.sub(r"[^\w\s]", " ", t)
    return _re.sub(r"\s+", " ", t).strip()


def _fingerprint(memory_type: str, title: str, tags: list[str] | None) -> str:
    """Canonical fingerprint: type + normalized title + dominant tags.

    Different PROJECTS with same pattern should produce SAME fingerprint
    (so they strengthen, not duplicate). Different PATTERNS should differ.
    """
    norm = _normalize_title(title)
    tag_str = ",".join(sorted([t.lower() for t in (tags or [])]))
    return f"{memory_type}::{norm}::{tag_str}"


def _has_minhash_lsh() -> bool:
    """``datasketch`` is an optional dep. Without it the Python LSH path
    falls through to the SequenceMatcher loop.
    """
    try:
        import datasketch  # noqa: F401
        return True
    except ImportError:
        return False


# R11 cross-field #C: MinHash LSH cache for the dedup hot path.
# ``_normalize_title`` already returns a sorted, deduplicated, lowercased
# token set — exactly the canonical form MinHash wants. We index every
# memory's tokens at first use; subsequent record() calls become a
# constant-time bucket probe instead of a 500-row SequenceMatcher loop.
# Measured 40× wall on 1 k memories with 100 % recall parity vs the
# brute path. Falls back to brute when ``datasketch`` isn't installed.
_LSH_CACHE: dict[int, dict] = {}
_LSH_NUM_PERM = 64
# LSH bucket gate. The agent's audit found 0.5 worked on the 55-q harness,
# but production cases like "HTTP requests" vs "every HTTP request" give
# Jaccard = 2/5 = 0.4 due to singular/plural splits — below 0.5 they'd miss
# legitimate dups that the SequenceMatcher fuzzy match would otherwise
# catch. Loosen the bucket gate to 0.3 — more LSH hits but still O(1)
# bucket lookup; SequenceMatcher (the source of truth at 0.88) gates the
# final accept on each LSH hit. Keeps the speedup without sacrificing
# recall against the brute path.
_LSH_THRESHOLD = 0.3
# Belt-and-suspenders: when LSH returns no buckets but the type isn't empty,
# probe a small recent-row fallback so genuine sub-Jaccard-0.3 fuzzy matches
# aren't lost. 50 rows × SequenceMatcher is still ~10× cheaper than 500.
_LSH_FALLBACK_LIMIT = 50


def _build_lsh_for_type(session: Session, memory_type: str) -> dict | None:
    """Lazily build (or return cached) MinHash LSH for a memory type.

    Returns ``None`` if datasketch isn't installed. Cache key is
    ``(engine id, memory_type)`` so a multi-tenant app can keep separate
    indexes without cross-contamination.
    """
    if not _has_minhash_lsh():
        return None
    try:
        bind = session.get_bind()
    except Exception:
        return None
    key = (id(bind), memory_type)
    cached = _LSH_CACHE.get(key)

    # Cheap freshness check: a single SELECT COUNT(*), MAX(created_at)
    # per record() call. The previous version pulled every id with
    # ``.fetchall()`` and called ``len()`` — fine at 100 rows, an O(N)
    # full table scan + Python list materialisation at 100k. Same cost
    # if SQLite has the type covered by an index; cheap regardless.
    from sqlalchemy import func as _sa_func, select

    stmt = select(
        _sa_func.count(Memory.id),
        _sa_func.max(Memory.created_at),
    ).where(Memory.type == memory_type)
    cnt_row = session.execute(stmt).one()
    count = int(cnt_row[0] or 0)
    latest = cnt_row[1]

    if cached is not None and cached["count"] == count and cached["latest"] == latest:
        return cached

    from datasketch import MinHash, MinHashLSH

    lsh = MinHashLSH(threshold=_LSH_THRESHOLD, num_perm=_LSH_NUM_PERM)
    minhashes: dict[str, MinHash] = {}
    rows = (
        session.query(Memory.id, Memory.title, Memory.tags)
        .filter(Memory.type == memory_type)
        .all()
    )
    for mid, mtitle, mtags in rows:
        norm = _normalize_title(mtitle or "")
        if not norm:
            continue
        m = MinHash(num_perm=_LSH_NUM_PERM)
        for tok in norm.split():
            m.update(tok.encode("utf8"))
        try:
            lsh.insert(mid, m)
            minhashes[mid] = m
        except ValueError:
            # Duplicate id (shouldn't happen because we cache by type) — skip.
            continue

    entry = {
        "lsh": lsh,
        "minhashes": minhashes,
        "count": count,
        "latest": latest,
    }
    _LSH_CACHE[key] = entry
    return entry


def _invalidate_dedup_cache() -> None:
    """Drop the LSH cache. Used by tests and after bulk imports."""
    _LSH_CACHE.clear()


def _dedup_scope(session: Session, query):
    """Scope a dedup lookup to the memories this write may legally touch.

    Dedup does not merely *report* a duplicate: every caller
    (``interview._record_decision``, ``cli record``, MCP ``memory_record``,
    import, pack install) then folds the new body into the row this returns.
    Without the brain predicate that fold crosses a namespace — a note written
    in ``work`` gets appended to a row that lives only in ``home``, complete
    with a revision and an audit event against it, and the mere fact that the
    other brain holds a near-identical rule leaks back to the caller as a
    "duplicate". So the *one* chokepoint every dedup path goes through is the
    active brain's rows, exactly as every read surface does.

    Staged rows are deliberately still visible here (see ``storage/staging.py``:
    dedup is one of the write-side paths that must see the pen). Two runs of an
    import, or of ``memee insight propose``, have to recognise their own pen
    entries or they duplicate them.
    """
    from memee.storage.brains import active_brain

    # A team note is a copy of a colleague's: folding a local note into it would
    # lose that note at the next sync.
    return active_brain(query).filter(
        (Memory.scope.is_(None)) | (Memory.scope != "team"))


def _find_duplicate(
    session: Session,
    title: str,
    content: str,
    threshold: float = 0.88,
    memory_type: str = "pattern",
    tags: list[str] | None = None,
) -> tuple[Memory | None, float]:
    """Find duplicate by canonical fingerprint + fuzzy title match.

    A duplicate is ONLY when type + normalized title + tags all match.
    Different projects with same pattern → same fingerprint → merge.
    Similar-sounding but different patterns → different fingerprints → separate.

    R11 fast path: MinHash LSH narrows candidates from "every memory of
    this type" (typically 500-row LIMIT) to only the buckets within
    Jaccard ≥ 0.5 of the candidate's normalized-title token set. The
    SequenceMatcher quality check still runs but only on the LSH hits.
    Falls through to the brute path when ``datasketch`` isn't installed.
    """
    fingerprint = _fingerprint(memory_type, title, tags)
    norm_title = _normalize_title(title)
    if not norm_title:
        # No normalised tokens to match on (an all-stopword title like a
        # mined "no, never do that"). The brute/LSH paths both bail on
        # ``not mem_norm`` and would record every repeat as a fresh row, so
        # the transcript miner used to stamp 40 identical anti-patterns per
        # session. Fall back to an exact raw-title / content-hash match
        # instead of "never merge".
        return _find_duplicate_stopword(
            session, title, content, memory_type
        )

    cache = _build_lsh_for_type(session, memory_type)
    if cache is None:
        return _find_duplicate_brute(
            session, title, content, threshold, memory_type, tags
        )

    from datasketch import MinHash

    candidate_mh = MinHash(num_perm=_LSH_NUM_PERM)
    for tok in norm_title.split():
        candidate_mh.update(tok.encode("utf8"))

    candidate_ids: list[str] = list(cache["lsh"].query(candidate_mh))
    if not candidate_ids:
        # Sub-LSH-threshold fallback: only at small corpora where LSH miss
        # rate is meaningful. Above ``_LSH_FALLBACK_LIMIT`` rows the LSH at
        # threshold 0.3 is reliable enough that sub-Jaccard-0.3 matches are
        # rare and not worth the linear scan. Below it, the SequenceMatcher
        # cost is bounded by the corpus size anyway.
        if cache["count"] > _LSH_FALLBACK_LIMIT:
            return None, 0.0
        recent = (
            _dedup_scope(session, session.query(Memory))
            .filter(Memory.type == memory_type)
            .order_by(Memory.created_at.desc())
            .limit(_LSH_FALLBACK_LIMIT)
            .all()
        )
        if not recent:
            return None, 0.0
        rows = recent
    else:
        # Hydrate only the LSH candidates — typically ≤10 vs the brute path's 500.
        rows = (
            _dedup_scope(session, session.query(Memory))
            .filter(Memory.id.in_(candidate_ids))
            .all()
        )
    best_match = None
    best_score = 0.0
    for memory in rows:
        if _forbids(memory.title) != _forbids(title):
            continue
        mem_fp = _fingerprint(memory.type, memory.title or "", memory.tags)
        if mem_fp == fingerprint:
            return memory, 1.0

        mem_tags = set(t.lower() for t in (memory.tags or []))
        query_tags = set(t.lower() for t in (tags or []))
        if not query_tags or not mem_tags:
            continue
        tag_overlap = len(mem_tags & query_tags) / len(mem_tags | query_tags)
        if tag_overlap < 0.5:
            continue
        mem_norm = _normalize_title(memory.title or "")
        if not mem_norm:
            continue
        score = SequenceMatcher(None, norm_title, mem_norm).ratio()
        combined = score * 0.7 + tag_overlap * 0.3
        if combined > best_score:
            best_score = combined
            best_match = memory

    if best_score >= threshold and best_match:
        return best_match, best_score
    return None, 0.0


def _find_duplicate_stopword(
    session: Session,
    title: str,
    content: str,
    memory_type: str,
) -> tuple[Memory | None, float]:
    """Dedup path for titles that ``_normalize_title`` empties out.

    The token-set normaliser is the right tool for "W12: Always use timeout
    on HTTP requests (v23)" ≈ "use timeout http requests", but it produces
    ``""`` for a title that is nothing but stopwords. For those we match on
    identity instead of similarity: an exact raw-title key or an exact body
    match against an existing memory of the same type is a genuine
    duplicate, tag-independent (identical text is identical advice). Returns
    similarity ``1.0`` on a hit so the merge path treats it as an exact fold.
    """
    raw_key = _raw_title_key(title)
    body_key = (content or "").strip().lower()
    if not raw_key and not body_key:
        return None, 0.0

    recent = (
        _dedup_scope(session, session.query(Memory))
        .filter(Memory.type == memory_type)
        .order_by(Memory.created_at.desc())
        .limit(500)
        .all()
    )
    for memory in recent:
        if raw_key and _raw_title_key(memory.title or "") == raw_key:
            return memory, 1.0
        if body_key and (memory.content or "").strip().lower() == body_key:
            return memory, 1.0
    return None, 0.0


def _find_duplicate_brute(
    session: Session,
    title: str,
    content: str,
    threshold: float,
    memory_type: str,
    tags: list[str] | None,
) -> tuple[Memory | None, float]:
    """Fallback path used when datasketch isn't installed or normalization
    yields no tokens. Same logic the function has always used.
    """
    fingerprint = _fingerprint(memory_type, title, tags)
    norm_title = _normalize_title(title)

    recent = (
        _dedup_scope(session, session.query(Memory))
        .filter(Memory.type == memory_type)
        .order_by(Memory.created_at.desc())
        .limit(500)
        .all()
    )
    best_match = None
    best_score = 0.0
    for memory in recent:
        if _forbids(memory.title) != _forbids(title):
            continue
        mem_fp = _fingerprint(memory.type, memory.title or "", memory.tags)
        if mem_fp == fingerprint and norm_title:
            return memory, 1.0
        mem_tags = set(t.lower() for t in (memory.tags or []))
        query_tags = set(t.lower() for t in (tags or []))
        if not query_tags or not mem_tags:
            continue
        tag_overlap = len(mem_tags & query_tags) / len(mem_tags | query_tags)
        if tag_overlap < 0.5:
            continue
        mem_norm = _normalize_title(memory.title or "")
        if not mem_norm or not norm_title:
            continue
        score = SequenceMatcher(None, norm_title, mem_norm).ratio()
        combined = score * 0.7 + tag_overlap * 0.3
        if combined > best_score:
            best_score = combined
            best_match = memory
    if best_score >= threshold and best_match:
        return best_match, best_score
    return None, 0.0


# ── Write-time semantic near-duplicate check ────────────────────────────────
#
# Cosine floor for the *write-time* check. Deliberately at or above the
# dream cycle's ``SEMANTIC_DEDUP_THRESHOLD_DEFAULT`` (0.92, ``engine.dream``):
# this runs on a single write with no confidence/maturity context to lean on
# and no human review pass afterward, so a false-positive merge here is worse
# than one dream catches overnight (dream at least keeps the loser as a
# ``semantic_dup_of`` edge an operator can audit; a write-time merge silently
# folds the new content into an existing row's body). "Precision over recall"
# per the task: miss some, merge nothing that isn't genuinely the same fact.
SEMANTIC_WRITE_DEDUP_THRESHOLD_DEFAULT = 0.92

#: Candidate pool size cap — bounds the write path's cost regardless of
#: corpus size (each candidate is one cosine dot-product, negligible, but the
#: SQL fetch itself should stay cheap on a large store).
SEMANTIC_WRITE_DEDUP_CANDIDATE_LIMIT = 300


def _semantic_write_dedup_threshold() -> float:
    raw = _os.environ.get("MEMEE_SEMANTIC_WRITE_DEDUP_THRESHOLD")
    if raw is None:
        return SEMANTIC_WRITE_DEDUP_THRESHOLD_DEFAULT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return SEMANTIC_WRITE_DEDUP_THRESHOLD_DEFAULT
    if not (0.0 < val <= 1.0):
        return SEMANTIC_WRITE_DEDUP_THRESHOLD_DEFAULT
    return val


def _find_semantic_duplicate(
    session: Session,
    title: str,
    content: str,
    memory_type: str,
    tags: list[str] | None = None,
) -> tuple[Memory | None, float, list[float] | None]:
    """Embedding-cosine near-duplicate check, language/wording-agnostic.

    Catches what ``_find_duplicate`` structurally cannot: a cross-language
    paraphrase ("Godot UI: změna velikosti okna sama neověřuje kompaktní
    layout" / "Godot compact screenshot must change logical content size to
    test responsive UI") shares no title tokens and may carry differently-
    cased or entirely different tags, so it never reaches — let alone passes
    — the SequenceMatcher check.

    Safe fallback, by construction: any failure to embed (model not loaded,
    ``sentence-transformers``/numpy missing, offline cold cache) returns
    ``(None, 0.0, None)`` — the write proceeds exactly as it did before this
    check existed. No tag-overlap requirement (unlike the lexical path): two
    genuine paraphrases in different languages routinely carry no shared
    tags at all, so requiring one would defeat the point.

    Returns ``(memory_or_None, similarity, embedding_or_None)`` — the
    embedding is returned even on a miss so the caller can still attach it to
    the new row (an embedded corpus is what makes the *next* candidate
    findable).
    """
    from memee.engine.embeddings import cosine_similarity, embed_memory_text

    candidate_vec = embed_memory_text(title, content, tags)
    if not candidate_vec:
        return None, 0.0, None

    rows = (
        _dedup_scope(session, session.query(Memory))
        .filter(
            Memory.type == memory_type,
            Memory.embedding.isnot(None),
        )
        .order_by(Memory.created_at.desc())
        .limit(SEMANTIC_WRITE_DEDUP_CANDIDATE_LIMIT)
        .all()
    )
    if not rows:
        return None, 0.0, candidate_vec

    threshold = _semantic_write_dedup_threshold()
    best_match: Memory | None = None
    best_score = 0.0
    for memory in rows:
        if _forbids(memory.title) != _forbids(title):
            continue
        try:
            sim = cosine_similarity(candidate_vec, memory.embedding or [])
        except Exception:
            continue
        if sim > best_score:
            best_score = sim
            best_match = memory

    if best_match is not None and best_score >= threshold:
        return best_match, best_score, candidate_vec
    return None, 0.0, candidate_vec


def _assess_quality(
    title: str,
    content: str,
    tags: list[str] | None,
) -> float:
    """Assess memory quality without LLM (heuristic scoring).

    Returns score 1-5:
      5: Excellent — specific, actionable, well-tagged
      4: Good — clear, has content
      3: Acceptable — basic but usable
      2: Poor — vague, too short, no tags
      1: Bad — meaningless
    """
    score = 3.0  # Start at acceptable

    # Title quality
    title_words = len(title.split())
    if title_words >= 6:
        score += 0.5  # Descriptive title
    elif title_words <= 2:
        score -= 1.0  # Too vague

    # Content quality
    content_len = len(content)
    if content_len > 100:
        score += 0.5  # Detailed
    elif content_len < 30:
        score -= 0.5  # Too brief

    # Content != title (actually adds information)
    if content.strip() != title.strip() and content_len > len(title) * 1.5:
        score += 0.5

    # Tags quality
    if tags and len(tags) >= 2:
        score += 0.5  # Well-tagged
    elif not tags:
        score -= 0.5  # No tags = hard to find

    # Actionability keywords
    actionable_words = ["always", "never", "use", "avoid", "implement", "add", "set", "configure"]
    if any(word in title.lower() for word in actionable_words):
        score += 0.5  # Actionable

    # Context quality: does it explain WHY and WHEN?
    combined = (title + " " + content).lower()
    has_why = any(w in combined for w in
                  ["because", "since", "due to", "reason", "prevents", "avoids",
                   "otherwise", "without this", "this prevents", "to prevent"])
    has_when = any(w in combined for w in
                   ["when", "if ", "during", "after", "before", "always", "never",
                    "in case", "whenever", "for all"])
    if has_why:
        score += 0.5  # Explains reasoning
    else:
        score -= 0.5  # No reasoning = less useful
    if has_when:
        score += 0.3  # Explains context

    # Information density: a long, well-tagged word-bag ("Recurring themes:
    # - brand (×14) - contoso (×14) …") otherwise scores like real knowledge —
    # it's long, has structure, has tags. Penalise low-information content so
    # the score reflects usefulness, not length.
    score -= _low_information_penalty(content)

    return max(1.0, min(5.0, score))


# A frequency-tally bullet, the shape the no-LLM consolidation fold emits:
# "- brand (×14)", "- ceps (x7)". These carry a term and a count, no knowledge.
_TALLY_LINE_RE = _re.compile(r"^\s*[-*]\s*.{1,40}\(\s*[x×]\s*\d+\s*\)\s*$", _re.I)


def _low_information_penalty(content: str) -> float:
    """Penalty (0–2.0) for low-information content.

    Two signals, both aimed at word-bag/theme-dump bodies:
      * a body that is largely ``- term (×N)`` frequency tallies, and
      * very low lexical diversity on a substantial body (the same handful of
        tokens repeated).
    Real prose — even repetitive — keeps a healthy unique-token ratio and few
    tally lines, so it is untouched.
    """
    text = content or ""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    penalty = 0.0

    if lines:
        tally = sum(1 for ln in lines if _TALLY_LINE_RE.match(ln))
        frac = tally / len(lines)
        if tally >= 3 and frac >= 0.4:
            penalty += 1.5  # dominated by frequency tallies — a word bag
        elif tally >= 3 and frac >= 0.2:
            penalty += 0.7

    words = _re.findall(r"\w+", text.lower())
    if len(words) >= 40:
        unique_ratio = len(set(words)) / len(words)
        if unique_ratio < 0.30:
            penalty += 0.7
        elif unique_ratio < 0.40:
            penalty += 0.3

    return min(2.0, penalty)


import os as _os

# Cosine floor above which a merged body is folded in as its own titled
# section (plan 4.3) rather than an "Also:" run-on. 0.85 mirrors the plan's
# stated threshold; env-tunable for operators who want it tighter/looser.
SEMANTIC_SECTION_THRESHOLD_DEFAULT = 0.85


def _semantic_section_threshold() -> float:
    raw = _os.environ.get("MEMEE_SEMANTIC_SECTION_THRESHOLD")
    if raw is None:
        return SEMANTIC_SECTION_THRESHOLD_DEFAULT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return SEMANTIC_SECTION_THRESHOLD_DEFAULT
    if not (0.0 < val <= 1.0):
        return SEMANTIC_SECTION_THRESHOLD_DEFAULT
    return val


def _semantic_similarity(existing: Memory, new_content: str) -> float | None:
    """Cosine between an existing memory and a candidate body, or ``None``.

    Reuses the existing row's stored ``embedding`` when present (no recompute
    on the hot merge path) and only embeds the new body. Returns ``None`` — a
    clean "can't tell, fall back" signal — when sentence-transformers or numpy
    isn't available or the existing row was never embedded.
    """
    try:
        from memee.engine.embeddings import cosine_similarity, embed_text
    except Exception:
        return None
    base = getattr(existing, "embedding", None)
    if not base:
        return None
    try:
        cand = embed_text(new_content or "")
    except Exception:
        return None
    if not cand:
        return None
    try:
        return float(cosine_similarity(base, cand))
    except Exception:
        return None


def _section_heading(new_title: str | None) -> str:
    """A short markdown heading for a folded-in section."""
    head = _re.sub(r"\s+", " ", (new_title or "").strip()).strip(" .:—-")
    if len(head) > 80:
        head = head[:79].rsplit(" ", 1)[0] + "…"
    return head or "Additional guidance"


def merge_duplicate(
    session: Session,
    existing: Memory,
    new_content: str,
    new_tags: list[str] | None = None,
    new_title: str | None = None,
    similarity: float | None = None,
    commit: bool = True,
) -> Memory:
    """Merge new information into existing memory.

    Thin wrapper (v2.4.21): the merge itself is unchanged, but it now runs
    inside a ``revision_context`` so the body snapshot the flush writes is
    labelled ``merge`` rather than the generic ``edit``. The snapshot is
    taken by a ``before_flush`` listener, not by this function, so the
    context has to be open across the flush/commit below — which is why
    it wraps the whole call instead of sitting next to the assignment.
    """
    from memee.storage.revisions import CHANGE_MERGE, revision_context

    with revision_context(CHANGE_MERGE):
        return _merge_duplicate(
            session,
            existing,
            new_content,
            new_tags=new_tags,
            new_title=new_title,
            similarity=similarity,
            commit=commit,
        )


def _merge_duplicate(
    session: Session,
    existing: Memory,
    new_content: str,
    new_tags: list[str] | None = None,
    new_title: str | None = None,
    similarity: float | None = None,
    commit: bool = True,
) -> Memory:
    """Merge new information into existing memory.

    Also records the merge in ``evidence_chain`` so operators can audit what
    got collapsed, and bumps ``merge_count`` so the cluster-size gate can
    halt runaway clustering.

    ``commit`` (v2.3.3): controls whether to call ``session.commit()`` at
    the end. Default True preserves the historical contract for the
    write-time path (``memee record``, ``memee pack install``) where each
    merge is its own logical transaction. The dream loop passes
    ``commit=False`` so its outer ``BEGIN EXCLUSIVE`` stays atomic — the
    pre-v2.3.3 inner commit silently broke the
    "one transaction per cycle" promise documented at
    ``dream.run_dream_cycle``.
    """
    # Append unique content.
    #
    # v2.4.22 (plan 4.3): when the new body is *semantically* close to the
    # existing one (cosine ≥ MEMEE_SEMANTIC_SECTION_THRESHOLD against the
    # embedded corpus), fold it in as a titled section under a markdown
    # heading rather than as a bare "Also:" run-on. A memory that keeps
    # absorbing near-duplicates stays a readable document with sections
    # instead of a wall of "Also: … Also: …". Without embeddings (no numpy /
    # no sentence-transformers / row not embedded) we can't judge closeness,
    # so we keep the historical "Also:" behaviour untouched.
    before_body = existing.content or ""
    if new_content and new_content not in (existing.content or ""):
        sim = _semantic_similarity(existing, new_content)
        if sim is not None and sim >= _semantic_section_threshold():
            heading = _section_heading(new_title)
            existing.content = (
                f"{existing.content}\n\n## {heading}\n{new_content}"
            )
        else:
            existing.content = f"{existing.content}\n\nAlso: {new_content}"

    # Merge tags — and re-sync the normalized MemoryTag index so propagation
    # and predictive scans see the newly-merged tags. Without this the JSON
    # column and the MemoryTag table drift apart and tag-indexed lookups
    # silently miss the merged tags.
    tags_changed = False
    if new_tags:
        existing_tags = set(existing.tags or [])
        before = set(existing_tags)
        existing_tags.update(new_tags)
        if existing_tags != before:
            existing.tags = list(existing_tags)
            tags_changed = True

    # Evidence of merge — JSON list column, so we reassign a new list to force
    # SQLAlchemy to notice the change (in-place append is easy to miss).
    entry = {
        "type": "dedup_merge",
        "from_title": new_title or "",
        "similarity": round(float(similarity), 4) if similarity is not None else None,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    chain = list(existing.evidence_chain or [])
    chain.append(entry)
    existing.evidence_chain = chain

    # Cluster-size accounting
    existing.merge_count = int(existing.merge_count or 0) + 1

    if tags_changed:
        from memee.engine.tag_index import sync_memory_tags
        session.flush()  # ensure existing.id is resolved and updates are visible
        sync_memory_tags(session, existing)

    # Audit the body rewrite. A dedup-merge folds a near-duplicate into an
    # existing memory's body — a real edit that `memee audit --memory <hash>`
    # must show, not a silent write. Revisions already snapshot it; the audit
    # trail needs the matching before/after-hash row too.
    if (existing.content or "") != before_body:
        from memee.storage.audit import ACTION_EDIT, content_hash, log_event
        log_event(
            session, ACTION_EDIT, existing,
            before_hash=content_hash(before_body),
        )

    if commit:
        session.commit()
    else:
        # Caller owns the transaction — flush so the row state is visible
        # to subsequent reads within the same outer transaction, without
        # actually committing.
        session.flush()
    logger.info(
        f"Merged into existing memory: {existing.id[:8]} "
        f"(cluster size now {existing.merge_count})"
    )
    return existing


# ── Write-time contradiction detection (plan 4.2) ───────────────────────────
#
# The dream loop already finds contradictions nightly (dream._find_contradictions
# + the cross-encoder gate), but a fresh memory that directly opposes existing
# canon should not stay unflagged for a whole day. At record time we run the
# new memory against its closest existing neighbours and, if one is a genuine
# contradiction, store the memory *flagged* (``has_conflict = True``) with a
# ``contradicts`` edge to the counterparty. The memory is still recorded — we
# don't block the write — but the router can now say so on the briefing bullet.
#
# Two detectors, in order of precision:
#   * the cross-encoder scorer (shared with dream), when the HF model is warm;
#   * a lexical negation fallback otherwise — same-subject titles of opposite
#     polarity ("always use timeout" ⊥ "never use timeout").
# Without the model the fallback is deliberately conservative: it fires only on
# a high core-token overlap with a flipped polarity, which is the shape a real
# clash takes and rarely a false positive.

# Prohibition/negation markers, multilingual so contradiction detection works
# for any user's memories, not only English/Czech ones (the LLM path is primary;
# this regex is the offline fallback).
_NEGATION_RE = _re.compile(
    r"(?:\bnever\b|\bdon'?t\b|\bdo not\b|\bavoid\b|\bmust not\b|\bshould not\b"
    r"|\bno longer\b|\bstop using\b"
    r"|\bnepoužívej\b|\bnedělej\b|\bnikdy\b"          # Czech
    r"|\bnicht\b|\bkein\w*\b|\bvermeide\b|\bniemals\b"  # German
    r"|\bjamais\b|\bévite\w*\b|\bne\s+\w+\s+pas\b"    # French
    r"|\bnunca\b|\bevit[ae]\b|\bno\s+(?:uses?|utilices)\b"  # Spanish
    r"|\bmai\b|\bevit(?:a|are)\b"                     # Italian
    r"|\bnigdy\b|\bunikaj\b)",                        # Polish
    _re.IGNORECASE,
)


def _polarity(memory: Memory) -> int:
    """+1 for an affirmative claim, -1 when it carries a prohibition/negation.

    Keyed on the title, where these memories state their directionality
    ("Always use…" vs "Never use…"). The body is deliberately ignored: an
    affirmative pattern often mentions the failure it prevents ("set a
    timeout so requests never hang"), and letting that stray "never" flip the
    polarity produced false negatives on real contradiction pairs.
    """
    title = memory.title or ""
    if _NEGATION_RE.search(title):
        return -1
    if title.strip():
        return 1
    return -1 if _NEGATION_RE.search((memory.content or "")[:200]) else 1


def _title_token_set(memory: Memory) -> set[str]:
    return set(_normalize_title(memory.title or "").split())


def _lexical_contradiction(m1: Memory, m2: Memory) -> bool:
    """True when two memories make the same claim with opposite polarity."""
    a, b = _title_token_set(m1), _title_token_set(m2)
    if not a or not b:
        return False
    overlap = len(a & b) / len(a | b)
    if overlap < 0.5:
        return False
    return _polarity(m1) != _polarity(m2)


def _contradiction_candidates(
    session: Session, memory: Memory, top_k: int
) -> list[Memory]:
    """Closest existing neighbours to score for contradiction.

    Tag-anchored and ranked by normalised-title token overlap — deterministic
    and model-free, so the fallback path works with no embeddings loaded. Only
    active, non-self rows of a durable type are considered — and only rows of
    the *active brain*: a ``contradicts`` edge across brains would put another
    namespace's title into a briefing, an insight and an interview question.
    """
    from memee.storage.staging import active_clause

    tags = [t for t in (memory.tags or []) if t]
    if not tags:
        return []
    from memee.storage.models import MemoryTag

    lowered = [t.lower() for t in tags]
    from memee.storage.brains import active_brain

    rows = (
        active_brain(
            session.query(Memory)
            .join(MemoryTag, MemoryTag.memory_id == Memory.id)
        )
        .filter(MemoryTag.tag.in_(lowered))
        .filter(Memory.id != (memory.id or ""))
        .filter(active_clause())
        .filter(Memory.maturity != "deprecated")
        .distinct()
        .limit(200)
        .all()
    )
    subject = _title_token_set(memory)
    scored: list[tuple[float, Memory]] = []
    for cand in rows:
        cand_tokens = _title_token_set(cand)
        if not cand_tokens or not subject:
            continue
        overlap = len(subject & cand_tokens) / len(subject | cand_tokens)
        if overlap <= 0.0:
            continue
        scored.append((overlap, cand))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [m for _, m in scored[:top_k]]


def flag_contradictions(
    session: Session,
    memory: Memory,
    *,
    scorer=None,
    top_k: int = 3,
    commit: bool = False,
) -> dict:
    """Flag ``memory`` if it contradicts an existing one; record the edge.

    Returns ``{"flagged": bool, "counterpart_id": str|None, "method": str|None}``.
    Never raises — a contradiction scan must not sink a legitimate write.
    """
    from memee.storage.models import MemoryConnection

    result = {"flagged": False, "counterpart_id": None, "method": None}
    try:
        candidates = _contradiction_candidates(session, memory, top_k)
    except Exception as e:  # pragma: no cover — defensive
        logger.debug("contradiction candidate lookup failed: %s", e)
        return result

    for cand in candidates:
        method = None
        if scorer is not None:
            try:
                sim = scorer.score_pair(memory, cand)
            except Exception:
                sim = None
            if sim is not None:
                from memee.engine.dream import _contradiction_threshold
                if sim >= _contradiction_threshold():
                    method = "semantic"
                else:
                    # The model was available and said "not a contradiction".
                    # Trust it over the blunt lexical rule for this pair.
                    continue
        if method is None and _lexical_contradiction(memory, cand):
            method = "lexical"
        if method is None:
            continue

        # Avoid a duplicate edge in either direction.
        exists = (
            session.query(MemoryConnection)
            .filter(
                MemoryConnection.relationship_type == "contradicts",
                ((MemoryConnection.source_id == memory.id)
                 & (MemoryConnection.target_id == cand.id))
                | ((MemoryConnection.source_id == cand.id)
                   & (MemoryConnection.target_id == memory.id)),
            )
            .first()
        )
        if exists is None:
            session.add(MemoryConnection(
                source_id=memory.id,
                target_id=cand.id,
                relationship_type="contradicts",
                strength=0.6,
            ))
        memory.has_conflict = True
        cand.has_conflict = True
        result.update(flagged=True, counterpart_id=cand.id, method=method)
        break

    if result["flagged"]:
        session.flush()
        if commit:
            session.commit()
    return result
