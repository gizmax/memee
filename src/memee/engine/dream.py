"""Dream Mode: sleep-time compute for organizational knowledge.

Nightly process that:
1. Auto-connects related memories (builds the graph)
2. Identifies contradictions between patterns
3. Infers ``depends_on`` and ``supersedes`` edges (R9)
4. Folds semantic duplicates into their canonical entry (v2.2.4)
5. Boosts confidence of well-connected memories
6. Proposes promotions for memories near thresholds
7. Generates digest of what the org learned

This runs as a batch job, not real-time.
"""

from __future__ import annotations

import logging
import os
import re
from collections import defaultdict
from contextlib import contextmanager
from typing import Any

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from memee.engine.confidence import evaluate_maturity
from memee.engine.lifecycle import run_aging_cycle
from memee.storage.models import (
    MaturityLevel,
    Memory,
    MemoryConnection,
    MemoryType,
    utcnow,
)
# v2.4.21 staging (plan 4.4): every pass in this module reads the corpus
# to change it — connect, infer, fold, promote. Staged rows are drafts
# nobody has approved, so they take part in none of it.
from memee.storage.brains import active_brain
from memee.storage.staging import active_memories


def _own(query):
    """Without copies of team notes: a pass that rewrites or folds text must
    leave those alone (``memee.team``)."""
    return _scoped(query).filter((Memory.scope.is_(None)) | (Memory.scope != "team"))


def _scoped(query):
    """Every dream candidate pool: the active brain's circulating rows only.

    dream's passes build cross-memory connections and propose promotions;
    without the brain filter they spanned namespaces (edges crossing the
    boundary storage.brains promises to enforce). Wraps the staging filter
    so a staged draft is still excluded everywhere too.
    """
    return active_brain(active_memories(query))


# Maintenance markers written BY dream/lifecycle onto a memory's tag list — they
# describe the memory's housekeeping state, not its subject. They must not count
# as shared subject-tags when auto_connect builds the graph, or two unrelated
# weak memories both flagged ``needs-review`` would get a spurious edge (and
# dream would stop being idempotent — the flag appears on run 1 and forges the
# edge on run 2).
_MAINTENANCE_TAGS = frozenset({"needs-review", "ineffective-warning"})


def _semantic_tags(memory) -> set:
    """A memory's subject tags: lowercased, minus housekeeping/provenance markers.

    Two fixes bundled into one helper because they're the same bug:
      * case folding — a raw-case comparison (``"Godot"`` vs ``"godot"``)
        silently missed real overlap between two tag lists that describe the
        same subject in different case, the same class of miss that let a
        genuine cross-language duplicate pair through the semantic dedup
        pass's tag gate (see ``_semantic_dedup_pass``);
      * ``engine.propagation.topical_tags`` — import/decompose bookkeeping
        tags (``import``, ``claude``, ``project:<name>``, …) aren't a
        subject either, and without filtering them a "shared tag" could be
        nothing but shared provenance (two unrelated import-derived rows
        both tagged ``import`` and ``claude``).
    """
    from memee.engine.propagation import topical_tags

    return topical_tags(memory.tags) - _MAINTENANCE_TAGS


def _same_realm(m1, m2) -> bool:
    """Two memories share a realm. dream must not build edges across the
    professional/personal/project boundary: the professional realm is the one
    that propagates cross-project, and a cross-realm edge lets a personal memory
    lift a professional memory's confidence (and be reached via graph traversal)."""
    return (m1.realm or "professional") == (m2.realm or "professional")


logger = logging.getLogger(__name__)

# ── R9 graph inference tunables ──
# These are deliberately strict to keep false positives down on small corpora.
# Loosen only after retrieval_eval shows the precision is holding.

# A `depends_on` edge requires the candidate target to have STRICTLY MORE
# specific tags than the source AND both memories above this confidence floor.
GRAPH_DEPENDS_MIN_CONFIDENCE = 0.6

# A `supersedes` edge requires:
#   1) full tag overlap (same niche), AND
#   2) (a) explicit textual cue ("instead of", "deprecated", "newer", etc.) OR
#      (b) confidence gap ≥ this AND maturity ordering A ≥ B AND B has
#          invalidation activity.
GRAPH_SUPERSEDES_MIN_GAP = 0.3
GRAPH_SUPERSEDES_INVALIDATION_RATIO = 0.2

# Textual cues that signal "memory A replaces memory B"
_SUPERSEDE_CUES = re.compile(
    r"\b(instead\s+of|instead\s+use|replac(?:ed|es|ing)|deprecated\s+in\s+favor"
    r"|newer\s+approach|better\s+approach|don'?t\s+use|avoid\s+using)\b",
    re.IGNORECASE,
)
_DEPENDS_CUES = re.compile(
    r"\b(requires?|prerequisite|first\s+(?:set\s+up|do|configure)|"
    r"depend(?:s|ent)\s+on|after\s+setting|once\s+you\s+have)\b",
    re.IGNORECASE,
)

# ── v2.2.4 semantic dedup tunables ──
#
# Quality gate's existing dedup pass (`engine/quality_gate.py`) catches
# lexical near-duplicates via SequenceMatcher on normalised titles. It
# misses semantic paraphrases — "User likes Vim", "user prefers Vim",
# "Vim is the user's editor of choice" share no token n-grams but mean
# the same thing. Letta issue #3116 and Mem0 audit #4573 both flag this
# exact failure mode (808 entries asserting the same preference).
#
# Memee already stores 256-dim embeddings (config-driven) for every memory; comparing
# them is the obvious second pass. We run it in dream rather than at
# write time so the write path stays cheap (no on-the-fly encode) and
# the merge has access to confidence/maturity stats that only stabilise
# overnight.
#
# Threshold: 0.92 cosine. Empirically the boundary where embeddings
# disagree on "same fact, different phrasing" vs "related but distinct".
# Below 0.92 the false-positive rate climbs sharply on tech docs (where
# "Always pass timeout to requests" and "Always set timeout on httpx"
# legitimately differ). Operators can tune via env var.
SEMANTIC_DEDUP_THRESHOLD_DEFAULT = 0.92
SEMANTIC_DEDUP_TAG_OVERLAP_MIN = 0.5
# Hard cap per cycle keeps the wall-clock bounded even if a corpus has
# many near-duplicates; the rest get folded on the next dream pass.
SEMANTIC_DEDUP_MAX_MERGES_PER_CYCLE = 100

# ── v2.4.8 contradiction semantic gate ──
#
# Pre-v2.4.8 the contradiction classifier flagged any (pattern,
# anti-pattern) pair that shared two tags. On a real 247-memory live
# install this produced 500 false positives — pairs like
# "Use connection pooling for SQLAlchemy" ⊥ "Never run CPU-bound code
# in the asyncio event loop" share `async, sqlalchemy` tags without
# semantically contradicting each other.
#
# Fix: gate the heuristic through the existing cross-encoder reranker.
# We score the (m1.title + body[:200]) text against m2's same shape;
# only pairs above ``MEMEE_CONTRADICTION_THRESHOLD`` (default 0.55)
# keep the ``contradicts`` label. Pairs below fall back to
# ``related_to`` — they're co-tagged advice, not contradictions.
#
# 0.55 is a starting estimate against the ms-marco-MiniLM-L-6-v2
# distribution. Operators can tune via env var; ``memee dream
# --rebuild-contradictions`` lets them re-evaluate the whole edge set
# after a tweak without waiting for natural churn.
CONTRADICTION_THRESHOLD_DEFAULT = 0.55


def _contradiction_threshold() -> float:
    """Cross-encoder threshold for contradiction classification, env-tunable.

    ``MEMEE_CONTRADICTION_THRESHOLD`` accepts any float. Out-of-range or
    unparseable values fall back to the default. We don't clamp to a
    [0, 1] window because the cross-encoder score is unbounded — a user
    setting it to 2.0 to require very strong signal is legitimate.
    """
    raw = os.environ.get("MEMEE_CONTRADICTION_THRESHOLD")
    if raw is None:
        return CONTRADICTION_THRESHOLD_DEFAULT
    try:
        return float(raw)
    except (TypeError, ValueError):
        return CONTRADICTION_THRESHOLD_DEFAULT


class _ContradictionScorer:
    """Thin per-cycle wrapper around the cross-encoder reranker.

    Why this exists separately from ``CrossEncoderReranker``: the
    reranker's API is shaped around (query, candidate-list) for search
    rerank. Dream needs pairwise scoring with caching across calls in
    one cycle, so this class:

      * Loads the cross-encoder once (delegated to the reranker's
        module-cached loader — same model, same weights, no double load).
      * Exposes ``score_pair(m1, m2)`` returning a float or ``None``.
      * Caches by ``(m1.id, m2.id)`` (order-insensitive) so the same
        pair isn't re-scored within a cycle.
      * Fails safe: if the cross-encoder can't load (no HF cache, no
        ``sentence-transformers``, network-offline cold install),
        ``score_pair`` returns ``None`` and ``_infer_relationship``
        treats the absence as "no claim → ``related_to``".

    Cost: ~5-50 ms per pair on CPU after warm-up. Dream is a nightly
    batch — at 500 candidate pairs this is well under a minute total,
    and the cache means subsequent passes inside the same cycle are
    free.
    """

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], float | None] = {}
        self._model: Any | None = None
        self._tried_load = False

    def _ensure_model(self) -> Any | None:
        if self._tried_load:
            return self._model
        self._tried_load = True
        try:
            from memee.engine.reranker import (
                _model_name_from_env,
                _try_load,
            )
        except Exception as e:  # pragma: no cover — defensive
            logger.debug("contradiction scorer: reranker import failed: %s", e)
            return None
        model_name = _model_name_from_env()
        if not model_name:
            return None
        self._model = _try_load(model_name)
        return self._model

    @staticmethod
    def _text_for(memory: Memory) -> str:
        title = (memory.title or "").strip()
        content = (memory.content or "")[:200].strip()
        if title and content:
            return f"{title} — {content}"
        return title or content

    def score_pair(self, m1: Memory, m2: Memory) -> float | None:
        """Return the cross-encoder score for the pair, or ``None`` if the
        model isn't available. Order-insensitive cache.
        """
        key = tuple(sorted([m1.id, m2.id]))
        if key in self._cache:
            return self._cache[key]
        model = self._ensure_model()
        if model is None:
            self._cache[key] = None
            return None
        try:
            score = model.predict([(self._text_for(m1), self._text_for(m2))])
        except Exception as e:
            logger.warning("contradiction scorer: predict failed: %s", e)
            self._cache[key] = None
            return None
        # ``predict`` returns numpy scalar / array; coerce to plain float.
        try:
            value = float(score[0])
        except (TypeError, IndexError, ValueError):
            try:
                value = float(score)
            except (TypeError, ValueError):
                self._cache[key] = None
                return None
        self._cache[key] = value
        return value


def _semantic_dedup_threshold() -> float:
    """Cosine threshold for semantic-dup detection, env-tunable.

    ``MEMEE_SEMANTIC_DEDUP_THRESHOLD`` accepts a float in (0.0, 1.0].
    Out-of-range or unparseable values fall back to the default.
    """
    raw = os.environ.get("MEMEE_SEMANTIC_DEDUP_THRESHOLD")
    if raw is None:
        return SEMANTIC_DEDUP_THRESHOLD_DEFAULT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return SEMANTIC_DEDUP_THRESHOLD_DEFAULT
    if not (0.0 < val <= 1.0):
        return SEMANTIC_DEDUP_THRESHOLD_DEFAULT
    return val


def run_dream_cycle(
    session: Session,
    *,
    rebuild_contradictions: bool | None = None,
    scorer: _ContradictionScorer | None = None,
) -> dict:
    """Run a full dream cycle.

    R11 concurrency #4: the cycle does many writes (auto-connect, dependency
    inference, supersession inference, boost, promotion). Each phase
    flushes incrementally; on the default WAL setup that's many small
    fsyncs. We open the cycle inside ``BEGIN EXCLUSIVE`` so the whole
    sequence runs in one transaction — net 1.17-1.21× faster dream wall
    in the R11 audit, at the cost of one cycle-long write lock (acceptable:
    dream is a nightly batch; concurrent readers are unaffected because
    WAL still permits reads during EXCLUSIVE).

    ``rebuild_contradictions`` (v2.4.8): when True (or when
    ``MEMEE_REBUILD_CONTRADICTIONS=1``), purge every existing
    ``contradicts`` edge before running auto-connect. Existing users
    whose graphs were polluted by the v2.4.7-and-earlier naive heuristic
    can pass this once to re-evaluate every pair under the new semantic
    gate. ``None`` falls through to the env var.

    Returns detailed stats about what was discovered and changed.
    """
    if rebuild_contradictions is None:
        env_val = os.environ.get("MEMEE_REBUILD_CONTRADICTIONS", "").strip().lower()
        rebuild_contradictions = env_val in {"1", "true", "yes", "on"}

    # Best-effort EXCLUSIVE; raw begin keeps the existing session-level
    # commit at the end working unchanged. If the connection is already
    # in a transaction (rare from callers but possible), fall through.
    try:
        session.execute(text("BEGIN EXCLUSIVE"))
    except Exception as e:
        logger.debug("dream: could not BEGIN EXCLUSIVE: %s", e)
    stats = {
        "connections_created": 0,
        "contradictions_found": 0,
        "contradictions_purged": 0,
        "well_connected": 0,
        "promotions_proposed": 0,
        "promotions_applied": 0,
        "meta_patterns": [],
        "digest": [],
        "errors": [],
    }

    @contextmanager
    def phase(name: str):
        """One pass after the commit: it may fail, the others still run, and
        the failure is reported instead of looking like "nothing to do"."""
        try:
            yield
        except Exception as exc:
            session.rollback()
            logger.warning("dream: %s failed", name, exc_info=True)
            detail = str(exc).strip().split("\n")[0][:200]
            stats["errors"].append(f"{name}: {type(exc).__name__}: {detail}")

    if rebuild_contradictions:
        # v2.4.8: wipe stale contradicts edges so the new semantic gate
        # gets a clean canvas. The exact-match WHERE keeps us from
        # touching depends_on / supersedes / supports / semantic_dup_of.
        purge_count = (
            session.query(MemoryConnection)
            .filter(MemoryConnection.relationship_type == "contradicts")
            .delete(synchronize_session=False)
        )
        stats["contradictions_purged"] = int(purge_count)
        session.flush()
        logger.info(
            "dream: --rebuild-contradictions purged %d stale contradicts edges",
            purge_count,
        )

    # v2.4.8 contradiction gate. Constructed once per cycle so the
    # cross-encoder is loaded at most one time, with per-pair caching.
    if scorer is None:
        scorer = _ContradictionScorer()

    stats["request_numbers_dropped"] = _drop_request_numbers(session)

    # Phase 0: Auto-propagate patterns to matching projects
    from memee.engine.propagation import run_propagation_cycle

    # commit=False: the whole dream cycle is one transaction (BEGIN EXCLUSIVE
    # above). Propagation's own commit would end it early and leave a half-
    # consolidated DB if a later pass raises.
    prop_stats = run_propagation_cycle(
        session, confidence_threshold=0.50, max_propagations=500, commit=False,
    )
    stats["propagated_links"] = prop_stats["total_new_links"]

    # Phase 1: Auto-connect related memories
    connect_stats = _auto_connect(session, scorer=scorer)
    stats["connections_created"] = connect_stats["created"]

    # Phase 1b: Infer depends_on edges (R9). Strict gates keep false-positive
    # rate down: textual cues OR strict tag-superset hierarchy.
    deps_stats = _infer_dependencies(session)
    stats["dependencies_inferred"] = deps_stats["created"]
    stats["digest"].extend(deps_stats["digest"])

    # Phase 1c: Infer supersedes edges (R9). Even stricter gates because a
    # bad supersession edge directly hides the wrong memory in briefing.
    supers_stats = _infer_supersessions(session)
    stats["supersessions_inferred"] = supers_stats["created"]
    stats["digest"].extend(supers_stats["digest"])

    # Phase 1d-pre: backfill embeddings for any circulating memory that
    # doesn't have one yet. ``_semantic_dedup_pass`` (below) can only compare
    # rows the embedded corpus matrix actually includes, and nothing embeds a
    # memory at write time by default (the write path stays cheap — see that
    # pass's own docstring) — so a store that has never run ``memee embed``
    # has an empty matrix and the pass silently finds nothing, no matter how
    # many real duplicates exist. Brain-scoped (mirrors every other dream
    # pass); best-effort, never fails the cycle.
    backfill_stats = _backfill_embeddings(session)
    stats["embeddings_backfilled"] = backfill_stats["embedded"]

    # Phase 1d (v2.2.4): Fold semantic duplicates that the write-time
    # lexical dedup missed. Runs AFTER supersessions so a "B replaces A"
    # relationship is on the graph before we'd otherwise quietly merge
    # them — the existing-edge guard in _semantic_dedup_pass leaves those
    # pairs alone. Runs BEFORE contradictions so a freshly-folded loser
    # doesn't get reported as contradicting its winner.
    semdup_stats = _semantic_dedup_pass(session)
    stats["semantic_duplicates_merged"] = semdup_stats["merged"]
    stats["digest"].extend(semdup_stats["digest"])

    # Phase 2: Find contradictions
    contradictions = _find_contradictions(session)
    stats["contradictions_found"] = len(contradictions)
    stats["digest"].extend(
        f"CONTRADICTION: '{c['memory_a_title']}' vs '{c['memory_b_title']}'"
        for c in contradictions
    )

    # Phase 2b: a flagged memory whose ``contradicts`` counterparty is
    # validated/canon has lost - fractional behavioural beta, once per pair.
    # Part of this cycle's transaction (commit=False).
    try:
        from memee.engine.behavioral import record_conflict_losses

        stats["conflict_losers"] = record_conflict_losses(
            session, commit=False
        )["losers"]
    except Exception as e:  # pragma: no cover - a pass, never the cycle
        logger.debug("dream: conflict-loss pass failed: %s", e)

    # Phase 3: Count well-connected memories (informational — no longer
    # mutates confidence; see _count_well_connected_memories docstring)
    well_connected_count = _count_well_connected_memories(session)
    stats["well_connected"] = well_connected_count

    # Phase 4: Propose and apply promotions
    promo_stats = _propose_promotions(session)
    stats["promotions_proposed"] = promo_stats["proposed"]
    stats["promotions_applied"] = promo_stats["applied"]

    # Phase 5: Extract meta-patterns
    meta = _extract_meta_patterns(session)
    stats["meta_patterns"] = meta

    # Phase 5b (plan 4.x — Recuris failure-driven revision): a lesson whose
    # application keeps failing is rewritten and degraded, not merely
    # confidence-penalised. Runs before aging so aging still sees the demotion.
    revision_stats = _failure_driven_revision(session)
    stats["failure_revised"] = revision_stats["revised"]
    stats["digest"].extend(revision_stats["digest"])

    # Phase 5c (plan 4.5 — size discipline): split a memory that has grown
    # past MEMEE_MAX_CONTENT_BYTES into part_of children on heading
    # boundaries, keeping the parent as a navigable index.
    split_stats = _split_oversized_memories(session)
    stats["memories_split"] = split_stats["split"]
    stats["digest"].extend(split_stats["digest"])

    # Phase 5d (quality refinement): recompute the heuristic quality for every
    # active memory (honest scores for search + app) and keep the review flag in
    # sync — so a fresh import and the drift of normal work both stay honest.
    refine_stats = _refine_quality(session)
    stats["quality_rescored"] = refine_stats["rescored"]
    stats["quality_flagged"] = refine_stats["flagged"]
    stats["quality_unflagged"] = refine_stats["unflagged"]
    stats["digest"].extend(refine_stats["digest"])

    # Phase 5e (usage decay): a memory that keeps being SURFACED but PASSED OVER
    # (the agent accepted a different result) drifts confidence down — the
    # down-side of the usage→confidence loop, so ignored memories fade instead
    # of cluttering every briefing.
    decay_stats = _decay_passed_over(session)
    stats["usage_decayed"] = decay_stats["decayed"]
    stats["digest"].extend(decay_stats["digest"])

    # Phase 5f (chronically ineffective warnings): an anti-pattern that the
    # post-task review keeps reporting as violated while the work succeeds,
    # and that has never once caused a mistake, is noise until proven
    # otherwise. Demote it once and flag it for review; never delete.
    ineff_stats = _flag_ineffective_warnings(session)
    stats["warnings_flagged_ineffective"] = ineff_stats["flagged"]
    stats["warnings_unflagged_ineffective"] = ineff_stats["unflagged"]
    stats["digest"].extend(ineff_stats["digest"])

    # Phase 6: Run aging cycle
    aging_stats = run_aging_cycle(session)

    session.commit()
    stats["aging"] = aging_stats

    # Everything below may wait for a model, so it runs after the commit: inside
    # the cycle's transaction a slow model kept every other writer out.
    # Phase 6b (LLM dedup judge): the fixed-threshold pass above only merges
    # pairs at or above ``SEMANTIC_DEDUP_THRESHOLD_DEFAULT`` (0.92) — real
    # duplicates below that (a genuine cross-language paraphrase) are left
    # alone on purpose, because lowering the fixed threshold also pulls in
    # unrelated pairs (see engine.dedup_judge's module docstring for the
    # measured example). Off by default (``MEMEE_DREAM_LLM=1``, same switch
    # the decompose LLM pass uses) — dream must never depend on a model
    # being up, and this asks an external process on every enabled run.
    with phase("duplicates"):
        llmdup_stats = _llm_dedup_pass(session)
        stats["llm_duplicates_merged"] = llmdup_stats["merged"]
        stats["llm_duplicates_judged"] = llmdup_stats["judged"]
        stats["digest"].extend(llmdup_stats["digest"])

    # Phase 6c (decompose): a "consolidated" import blob is a word-bag that
    # matches every query; break it into atomic children (one decision / fact
    # / lesson per bullet) and leave the parent as an index. Heuristic only in
    # the nightly run unless MEMEE_DREAM_LLM=1 — dream must never block on a
    # model being up. Brain-scoped, one commit per blob.
    with phase("import blobs"):
        decomp_stats = _decompose_consolidated(session)
        stats["memories_decomposed"] = decomp_stats["decomposed"]
        stats["decomposed_children"] = decomp_stats["children"]
        stats["digest"].extend(decomp_stats["digest"])

    # Phase 7: drain the session-LLM queue (``memee learn --drain``). The
    # SessionEnd hook only enqueues; without a scheduled drain nothing would
    # ever be extracted. Opt-in by configuration: it runs only when an
    # endpoint is set explicitly (``MEMEE_SESSION_LLM_BASE_URL``), so a
    # default install never reaches for a network. Everything it writes
    # lands in the staging pen; an unreachable endpoint leaves jobs queued
    # with backoff. Never fails the cycle. Same path as the LaunchAgent
    # worker: queue check first (empty queue = no request), one probe, then
    # the drain pinned to the live endpoint; a down endpoint burns no
    # ``attempts``.
    stats["session_lessons_staged"] = 0
    stats["session_llm_endpoint_down"] = False
    with phase("learn from sessions"):
        from memee.config import settings as _settings

        if _settings.session_llm_base_url:
            from memee.engine import session_llm as _session_llm

            limit = int(os.environ.get("MEMEE_DREAM_DRAIN_LIMIT", "50") or 50)
            drain_report = _session_llm.drain_if_alive(
                session, limit=limit, agent="dream",
            )
            stats["session_lessons_staged"] = int(
                drain_report.get("items_staged", 0)
            )
            stats["session_llm_endpoint_down"] = bool(
                drain_report.get("endpoint_down")
            )

    # Phase 7c: scope labels for memories recorded before intake labelled
    # them (``engine/scope_label``): project detail vs general knowledge, a
    # capped batch per night on whichever endpoint is alive.
    stats["scope_labelled"] = 0
    with phase("scope labels"):
        from memee.config import settings as _settings
        from memee.engine import scope_label as _scope_label

        if _settings.session_llm_base_url and _scope_label.dream_enabled():
            stats["scope_labelled"] = int(
                _scope_label.label_if_alive(session).get("labelled", 0)
            )

    # Phase 7d: consolidation (``engine/consolidate``): a cluster of variants
    # of one rule becomes one rule; the variants leave the briefing and stay
    # searchable. A few clusters per night on whichever endpoint is alive.
    stats["rules_consolidated"] = 0
    stats["variants_folded"] = 0
    with phase("consolidation"):
        from memee.config import settings as _settings
        from memee.engine import consolidate as _consolidate

        if _settings.session_llm_base_url and _consolidate.dream_enabled():
            _res = _consolidate.consolidate_if_alive(session)
            stats["rules_consolidated"] = int(_res.get("rules", 0))
            stats["variants_folded"] = int(_res.get("folded", 0))
            for _t in _res.get("titles", []):
                stats["digest"].append(f"CONSOLIDATED: variants folded into '{_t}'")

    # Phase 7e: decisions a newer one seems to have replaced. Only asked about
    # (the interview's question), never retired on a model's word.
    # Phase 7f: glosses in the user's other language, for search.
    # Phase 7g: notes a newer one changed get the correction attached.
    stats["decisions_questioned"] = 0
    stats["glosses_written"] = 0
    stats["notes_outdated"] = 0
    from memee.config import settings as _settings

    if _settings.session_llm_base_url:
        from memee.engine import currency, gloss, supersede

        with phase("replaced decisions"):
            stats["decisions_questioned"] = supersede.dream_pass(session)
        with phase("glosses"):
            stats["glosses_written"] = gloss.dream_pass(session)
        with phase("outdated notes"):
            stats["notes_outdated"] = currency.dream_pass(session)

    # Phase 7h: last month's report, once (``memee proof``).
    with phase("monthly report"):
        from memee.engine import proof as _proof

        if written := _proof.monthly(session):
            stats["digest"].append(f"monthly report: {written}")

    # Phase 8: staging auto-promotion (``memee stage auto``). The drain above
    # (and the regex miner) only ever write to the staging pen; with nobody
    # reviewing it, 398 extracted lessons sat unseen for a month. Rows that
    # waited long enough, score well, are not conflicted/sensitive/duplicate
    # and are not junk enter circulation as hypotheses; duplicates fold into
    # what already exists. ``MEMEE_STAGE_AUTO=0`` turns it off;
    # ``MEMEE_STAGE_AUTO_DROP_STALE=1`` also lets it delete junk and
    # 60-day-old rows that never qualified (default: keep them).
    stats["staged_promoted"] = 0
    stats["staged_merged"] = 0
    stats["staged_dropped"] = 0
    stats["staged_embedded"] = 0
    stats["staged_needs_human"] = 0
    with phase("staging"):
        from memee.engine import stage_auto

        if stage_auto.auto_enabled():
            # Phase 7b: give staged rows a vector first (status unchanged),
            # so auto_stage's semantic duplicate checks — against circulation
            # and inside the pen — can see them at all.
            stats["staged_embedded"] = _backfill_embeddings(
                session, staged=True,
            )["embedded"]
            auto_report = stage_auto.auto_stage(
                session, apply=True, drop_stale=stage_auto.drop_stale_default(),
            )
            stats["staged_promoted"] = auto_report["promoted"]
            stats["staged_merged"] = auto_report["merged"]
            stats["staged_dropped"] = auto_report["dropped"]
            stats["staged_needs_human"] = auto_report.get("needs_human", 0)
            if auto_report["promoted"] or auto_report["merged"]:
                stats["digest"].append(
                    f"staging: {auto_report['promoted']} promoted, "
                    f"{auto_report['merged']} merged into existing"
                )

    # Phase 9: context hygiene. Handoffs grow back every day (132 open after a
    # manual prune); thread consolidation + age-out used to be a manual
    # ``memee context prune --apply``. Same code, same audit events, every
    # night. ``MEMEE_DREAM_CONTEXT_PRUNE=0`` disables;
    # ``MEMEE_CONTEXT_MAX_AGE_DAYS`` sets the age-out horizon.
    stats["contexts_superseded"] = 0
    stats["contexts_aged_out"] = 0
    with phase("handoffs"):
        if os.environ.get("MEMEE_DREAM_CONTEXT_PRUNE", "1").strip().lower() not in (
            "0", "false", "no", "off",
        ):
            from memee.engine.context_store import (
                _default_max_age_days,
                prune_contexts,
            )

            prune = prune_contexts(
                session, older_than_days=_default_max_age_days(), dry_run=False,
            )
            stats["contexts_superseded"] = prune["superseded"]
            stats["contexts_aged_out"] = prune["aged_out"]
            if prune["superseded"] or prune["aged_out"]:
                stats["digest"].append(
                    f"contexts: {prune['superseded']} superseded, "
                    f"{prune['aged_out']} aged out"
                )

    # Phase 10: the proactive features that used to run only on request.
    # ``insight_events`` / ``interview_questions`` stayed empty for the life of
    # a real brain because ``memee insight`` / ``memee interview`` were pull-
    # only. Dream now (a) mints the day's interview question, (b) computes the
    # insight brief, persists it and writes the morning digest, and (c) once a
    # week asks the local model to *propose* profile facts into the staging
    # pen. SessionStart surfaces the result; per-prompt briefs never do. Every
    # step is switchable (``MEMEE_DREAM_INSIGHT`` / ``MEMEE_DREAM_INTERVIEW`` /
    # ``MEMEE_PROFILE_SYNTH`` = 0), needs no model to be useful, and never
    # fails the cycle. See ``engine/proactive.py`` and ``engine/profile_synth.py``.
    stats["insight_items"] = 0
    stats["insight_narrative"] = False
    stats["insight_digest"] = None
    stats["interview_question"] = None
    stats["profile_synth"] = "skipped"
    stats["profile_proposals_staged"] = 0
    with phase("insight"):
        from memee.engine import proactive

        question = proactive.run_interview_pass(session)
        if question:
            stats["interview_question"] = question.get("key")
        insight_stats = proactive.run_insight_pass(session, question=question)
        stats["insight_items"] = insight_stats.get("items", 0)
        stats["insight_narrative"] = insight_stats.get("narrative", False)
        stats["insight_digest"] = insight_stats.get("digest")
        if stats["insight_items"]:
            stats["digest"].append(
                f"insight: {stats['insight_items']} item(s) in today's digest"
            )

    with phase("profile"):
        from memee.engine import profile_synth

        synth = profile_synth.run_profile_synthesis(session)
        stats["profile_synth"] = synth["status"]
        stats["profile_proposals_staged"] = synth["staged"]
        if synth["staged"]:
            stats["digest"].append(
                f"profile: {synth['staged']} proposal(s) staged for review"
            )
    return stats


def _drop_request_numbers(session: Session) -> int:
    """Forget "conversation ids" that were only request counters.

    Until 3.0.1 an MCP write was stamped with the number of the request (1, 2,
    3 in every connection), so unrelated conversations looked like one: their
    handoffs closed each other and their notes counted as one session.
    """
    from memee.storage.models import AgentSession, ContextBlob

    def bad(value) -> bool:
        return bool(value) and len(value) <= 6 and value.isdigit()

    short = func.length(Memory.source_session) <= 6
    ids = {v for (v,) in session.query(Memory.source_session).filter(short).distinct()
           if bad(v)}
    dropped = 0
    if ids:
        dropped = (
            session.query(Memory).filter(Memory.source_session.in_(ids))
            .update({Memory.source_session: None, Memory.updated_at: Memory.updated_at},
                    synchronize_session=False)
        )
    gone = [v for (v,) in session.query(AgentSession.id)
            .filter(func.length(AgentSession.id) <= 6) if bad(v)]
    if gone:
        session.query(ContextBlob).filter(ContextBlob.session_id.in_(gone)).update(
            {ContextBlob.session_id: None, ContextBlob.updated_at: ContextBlob.updated_at},
            synchronize_session=False)
        session.query(AgentSession).filter(AgentSession.id.in_(gone)).delete(
            synchronize_session=False)
    session.flush()
    return dropped


def _auto_connect(
    session: Session,
    *,
    scorer: _ContradictionScorer | None = None,
) -> dict:
    """Connect memories that share 2+ tags.

    ``scorer`` is the per-cycle contradiction gate. Passed down
    explicitly rather than module-globalled so tests can inject a
    deterministic fake without monkey-patching the reranker module.
    """
    stats = {"created": 0}
    tag_index: dict[str, list[Memory]] = defaultdict(list)

    all_memories = _scoped(
        session.query(Memory).filter(
            Memory.maturity != MaturityLevel.DEPRECATED.value
        )
    ).all()

    for m in all_memories:
        for tag in _semantic_tags(m):
            tag_index[tag].append(m)

    # Find existing connections to avoid duplicates
    existing = set()
    for conn in session.query(MemoryConnection).all():
        existing.add((conn.source_id, conn.target_id))
        existing.add((conn.target_id, conn.source_id))

    seen = set()
    for tag, members in tag_index.items():
        # Limit to prevent quadratic explosion
        for i, m1 in enumerate(members[:30]):
            for m2 in members[i + 1 : 30]:
                pair = tuple(sorted([m1.id, m2.id]))
                if pair in seen or pair in existing:
                    continue

                if not _same_realm(m1, m2):
                    continue  # never bridge realms (privacy boundary)
                shared_tags = _semantic_tags(m1) & _semantic_tags(m2)
                if len(shared_tags) >= 2:
                    # Determine relationship type (semantic gate on
                    # contradicts; see _infer_relationship for the
                    # 2.4.8 false-positive rationale).
                    rel_type = _infer_relationship(m1, m2, scorer=scorer)
                    strength = min(len(shared_tags) / 5, 1.0)

                    conn = MemoryConnection(
                        source_id=pair[0],
                        target_id=pair[1],
                        relationship_type=rel_type,
                        strength=strength,
                    )
                    session.add(conn)
                    seen.add(pair)
                    stats["created"] += 1

    session.flush()
    return stats


def _existing_edge_types(session: Session) -> dict[tuple[str, str], str]:
    """Return ``{(source_id, target_id): relationship_type}`` for every
    non-expired edge in the graph. Used by R9 inference passes to skip pairs
    that already have an edge so we don't churn types on every dream run.
    """
    rows = session.query(
        MemoryConnection.source_id,
        MemoryConnection.target_id,
        MemoryConnection.relationship_type,
        MemoryConnection.expires_at,
    ).all()
    out: dict[tuple[str, str], str] = {}
    now = utcnow()
    for src, tgt, rtype, exp in rows:
        if exp is not None and exp < now:
            continue
        out[(src, tgt)] = rtype
    return out


def _infer_dependencies(session: Session) -> dict:
    """Infer ``depends_on`` edges between memories.

    Two signals:
      (a) **Tag hierarchy.** If memory B's tags are a strict superset of A's
          and both are at least VALIDATED with confidence ≥ floor, B is a
          specialisation that *depends on* A (the more general prerequisite).
      (b) **Textual cue in B's content.** "first set up X", "requires X",
          "prerequisite: X" inside B's body that names a token also present
          in A's title or tags.

    Idempotent: skips pairs that already have any edge. Edges expire when
    the source becomes DEPRECATED (handled separately in lifecycle).
    """
    stats = {"created": 0, "digest": []}
    # Only work over non-deprecated memories with enough confidence to be
    # worth depending on.
    candidates = _scoped(
        session.query(Memory).filter(
            Memory.maturity != MaturityLevel.DEPRECATED.value,
            Memory.confidence_score >= GRAPH_DEPENDS_MIN_CONFIDENCE,
        )
    ).all()
    if len(candidates) < 2:
        return stats

    existing = _existing_edge_types(session)
    title_index: dict[str, list[Memory]] = defaultdict(list)
    for m in candidates:
        for tok in re.findall(r"[A-Za-z][A-Za-z0-9]{3,}", (m.title or "").lower()):
            title_index[tok].append(m)

    seen: set[tuple[str, str]] = set()

    # (a) Tag-hierarchy pass — R10 perf bucketing.
    # The original O(N²) loop iterated every (b, a) pair across all
    # candidates. At 5 k memories the speed audit measured ~38 s. The
    # tag-superset gate is symmetric in tag-set cardinality: a candidate B
    # can only be the *more specialised* memory in a pair if its tag set is
    # strictly larger than some other A. So we bucket candidates by tag-set
    # cardinality and, for each B with |tags|=n, only walk candidates with
    # |tags|<n. Same edge yield, ~5× wall on 5 k.
    cands_by_size: dict[int, list[Memory]] = defaultdict(list)
    for c in candidates:
        n = len(c.tags or [])
        if n >= 2:
            cands_by_size[n].append(c)

    if not cands_by_size:
        return stats

    sizes = sorted(cands_by_size.keys())
    for size_b in sizes:
        smaller_pool: list[Memory] = []
        for size_a in sizes:
            if size_a >= size_b:
                break
            smaller_pool.extend(cands_by_size[size_a])
        if not smaller_pool:
            continue
        for b in cands_by_size[size_b]:
            b_tags = set(b.tags or [])
            for a in smaller_pool:
                if a.id == b.id:
                    continue
                a_tags = set(a.tags or [])
                if not a_tags or not a_tags.issubset(b_tags):
                    continue
                pair = (b.id, a.id)
                if pair in existing or pair in seen:
                    continue
                session.add(
                    MemoryConnection(
                        source_id=b.id,
                        target_id=a.id,
                        relationship_type="depends_on",
                        strength=min(len(a_tags) / max(len(b_tags), 1), 1.0),
                    )
                )
                seen.add(pair)
                stats["created"] += 1
                stats["digest"].append(
                    f"DEPENDS_ON (tag-hierarchy): '{b.title}' → '{a.title}'"
                )

    # (b) Textual-cue pass. For each memory B, scan content for cue regex
    # and look for an A whose title token shows up in the cue's tail.
    for b in candidates:
        body = (b.content or "")
        if not body:
            continue
        if not _DEPENDS_CUES.search(body):
            continue
        # Look for any candidate A whose title token appears verbatim in B's
        # body. We require token length ≥ 4 to avoid stopword matches.
        body_tokens = set(re.findall(r"[A-Za-z][A-Za-z0-9]{3,}", body.lower()))
        for tok in body_tokens:
            for a in title_index.get(tok, []):
                if a.id == b.id:
                    continue
                pair = (b.id, a.id)
                if pair in existing or pair in seen:
                    continue
                # Soft constraint: A and B must share at least one tag — keeps
                # the textual match from cross-domain false positives.
                if not (set(a.tags or []) & set(b.tags or [])):
                    continue
                session.add(
                    MemoryConnection(
                        source_id=b.id,
                        target_id=a.id,
                        relationship_type="depends_on",
                        strength=0.7,  # textual evidence is reasonably strong
                    )
                )
                seen.add(pair)
                stats["created"] += 1
                stats["digest"].append(
                    f"DEPENDS_ON (text-cue): '{b.title}' → '{a.title}'"
                )

    session.flush()
    return stats


def _infer_supersessions(session: Session) -> dict:
    """Infer ``supersedes`` edges (A replaces B).

    Strict gates because a wrong supersession edge directly hides B from
    briefing. Two acceptable triggers:
      (a) Explicit textual cue in A's body matching ``_SUPERSEDE_CUES``,
          combined with full tag-set match between A and B.
      (b) Confidence gap (A.conf − B.conf ≥ ``GRAPH_SUPERSEDES_MIN_GAP``)
          AND maturity(A) ≥ maturity(B) AND B has invalidation activity
          AND full tag-set match.

    Only inserts when no existing edge between the pair. Lifecycle gates
    kick in separately to avoid auto-deprecation.
    """
    stats = {"created": 0, "digest": []}
    maturity_order = {
        MaturityLevel.HYPOTHESIS.value: 0,
        MaturityLevel.TESTED.value: 1,
        MaturityLevel.VALIDATED.value: 2,
        MaturityLevel.CANON.value: 3,
    }

    candidates = _scoped(
        session.query(Memory).filter(
            Memory.maturity.in_(
                [
                    MaturityLevel.TESTED.value,
                    MaturityLevel.VALIDATED.value,
                    MaturityLevel.CANON.value,
                ]
            ),
        )
    ).all()
    if len(candidates) < 2:
        return stats

    # R10 perf: cardinality early-exit. Supersession requires *full* tag-set
    # equality between two memories, so memories whose tag-set is unique in
    # the corpus can never be a winner or a loser. Group first, drop singleton
    # buckets up front, then only loop over the remaining buckets. The speed
    # audit measured 4.74 s → ≤100 ms at 5 k memories thanks to this gate.
    bucketed: dict[frozenset, list[Memory]] = defaultdict(list)
    for m in candidates:
        if not m.tags:
            continue
        bucketed[frozenset(m.tags)].append(m)
    if not any(len(v) >= 2 for v in bucketed.values()):
        return stats

    existing = _existing_edge_types(session)

    # Re-bind to keep the rest of the function unchanged.
    by_tagset = bucketed

    for tagset, members in by_tagset.items():
        if len(members) < 2:
            continue
        # Sort: highest confidence + most mature first so the prefix is the
        # candidate "winner" we compare everyone else against.
        members.sort(
            key=lambda m: (
                maturity_order.get(m.maturity, -1),
                m.confidence_score,
            ),
            reverse=True,
        )
        winner = members[0]
        for other in members[1:]:
            if winner.id == other.id:
                continue
            pair = (winner.id, other.id)
            if pair in existing:
                continue

            # (a) textual-cue gate
            text_cue = bool(_SUPERSEDE_CUES.search(winner.content or ""))

            # (b) trajectory gate
            gap = (winner.confidence_score or 0.0) - (other.confidence_score or 0.0)
            mat_ok = maturity_order.get(winner.maturity, -1) >= maturity_order.get(
                other.maturity, -1
            )
            invalid_count = other.invalidation_count or 0
            valid_count = other.validation_count or 0
            inval_ratio = invalid_count / max(valid_count + invalid_count, 1)
            trajectory_ok = (
                gap >= GRAPH_SUPERSEDES_MIN_GAP
                and mat_ok
                and inval_ratio >= GRAPH_SUPERSEDES_INVALIDATION_RATIO
            )

            if not (text_cue or trajectory_ok):
                continue

            session.add(
                MemoryConnection(
                    source_id=winner.id,
                    target_id=other.id,
                    relationship_type="supersedes",
                    strength=min(0.5 + gap, 1.0),
                )
            )
            stats["created"] += 1
            cue = "text-cue" if text_cue else "trajectory"
            stats["digest"].append(
                f"SUPERSEDES ({cue}): '{winner.title}' replaces '{other.title}'"
            )

    session.flush()
    return stats


def _infer_relationship(
    m1: Memory,
    m2: Memory,
    *,
    scorer: _ContradictionScorer | None = None,
) -> str:
    """Infer the relationship type between two memories.

    v2.4.8: pattern + anti-pattern with overlapping tags no longer
    auto-classifies as ``contradicts``. The naive heuristic produced
    ~500 false positives on a 247-memory corpus (real user report) by
    flagging orthogonal advice that happened to share tags. We now
    gate the classification through a cross-encoder semantic score;
    pairs below ``MEMEE_CONTRADICTION_THRESHOLD`` (default 0.55) get
    the safer ``related_to`` label instead. When the scorer isn't
    available (no HF cache, sentence-transformers missing, offline
    install), we also fall back to ``related_to`` — no claim is
    better than a wrong one.
    """
    types = {m1.type, m2.type}
    if MemoryType.PATTERN.value in types and MemoryType.ANTI_PATTERN.value in types:
        if scorer is None:
            # Fail safe: without a scorer we can't tell contradiction
            # from co-tagged orthogonal advice. Returning ``related_to``
            # keeps the graph honest at the cost of losing genuine
            # contradictions on installs without the cross-encoder.
            return "related_to"
        sim = scorer.score_pair(m1, m2)
        if sim is None:
            return "related_to"
        threshold = _contradiction_threshold()
        return "contradicts" if sim >= threshold else "related_to"

    # Same type = related_to or supports
    if m1.type == m2.type:
        return "supports" if m1.type == MemoryType.PATTERN.value else "related_to"

    return "related_to"


# Bound the per-cycle embedding backfill so a store that has accumulated a
# large un-embedded backlog (e.g. a big historical import that ran before
# ``memee embed`` was ever invoked) doesn't turn one nightly dream run into a
# multi-hour encode job. Env-tunable; the remainder backfills on subsequent
# nightly cycles, same pattern as ``SEMANTIC_DEDUP_MAX_MERGES_PER_CYCLE``.
EMBED_BACKFILL_MAX_PER_CYCLE_DEFAULT = 500


def _embed_backfill_max() -> int:
    raw = os.environ.get("MEMEE_EMBED_BACKFILL_MAX")
    if raw is None:
        return EMBED_BACKFILL_MAX_PER_CYCLE_DEFAULT
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return EMBED_BACKFILL_MAX_PER_CYCLE_DEFAULT
    return val if val >= 0 else EMBED_BACKFILL_MAX_PER_CYCLE_DEFAULT


def _backfill_embeddings(session: Session, *, staged: bool = False) -> dict:
    """Embed un-embedded memories in the active brain (bounded).

    Best-effort: an unavailable embedding model (no sentence-transformers, no
    network on a cold HF cache) makes ``embed_memory_text`` return ``[]`` for
    everything, which this simply skips — it never raises and never blocks
    the rest of the dream cycle. Brain-scoped like every other pass in this
    module; a foreign-brain row is never embedded here.

    ``staged=False`` (phase 1c): circulating rows only, via ``_scoped``.
    ``staged=True`` (phase 7b, right before ``auto_stage``): rows in the
    staging pen. Only the vector is written — status stays ``staged``, and
    the row still takes part in no other pass — but without it
    ``stage_auto``'s semantic duplicate check could never fire for a staged
    row, and near-identical lessons entered circulation one copy at a time.
    Same ``MEMEE_EMBED_BACKFILL_MAX`` cap, counted separately.
    """
    stats = {"embedded": 0}
    try:
        from memee.engine.embeddings import embed_memory_text
    except Exception:  # pragma: no cover — defensive, mirrors embeddings.py's own fallback
        return stats

    cap = _embed_backfill_max()
    if cap <= 0:
        return stats

    base = session.query(Memory).filter(
        Memory.embedding.is_(None),
        Memory.maturity != MaturityLevel.DEPRECATED.value,
    )
    if staged:
        from memee.storage.staging import staged_memories

        scoped = active_brain(staged_memories(base))
    else:
        scoped = _scoped(base)
    rows = (
        scoped
        .order_by(Memory.created_at.desc())
        .limit(cap)
        .all()
    )
    for m in rows:
        try:
            vec = embed_memory_text(m.title, m.content, m.tags, gloss=m.summary)
        except Exception as e:  # pragma: no cover — a broken encode must not sink dream
            logger.debug("dream: embed backfill failed for %s: %s", m.id, e)
            continue
        if not vec:
            # Model unavailable this cycle — stop early rather than retry
            # every remaining row for the same failure.
            break
        m.embedding = vec
        stats["embedded"] += 1

    if stats["embedded"]:
        session.flush()
        from memee.engine.search import _invalidate_embedding_cache

        _invalidate_embedding_cache()
    return stats


def _semantic_dedup_pass(session: Session) -> dict:
    """Fold semantic-duplicate memories into their canonical entry (v2.2.4).

    Companion to the lexical dedup that the quality gate already runs at
    write time. The quality gate uses SequenceMatcher on normalised titles
    and catches "API keys in source" vs "Api Keys in Source"; semantic
    dedup uses the existing 256-dim embeddings (config-driven) and catches "user prefers
    Vim" vs "Vim is the editor the user likes".

    Pipeline:
      1. Pull the cached embedding matrix from search._embedded_corpus_matrix.
      2. Compute all-pairs cosine via one matrix multiply.
      3. For each upper-triangle pair with cosine ≥ threshold:
           - skip cross-type pairs
           - skip pairs where either side is DEPRECATED
           - skip pairs that already have ANY edge (depends_on,
             supersedes, contradicts, supports, related_to, …)
           - require tag overlap ≥ SEMANTIC_DEDUP_TAG_OVERLAP_MIN
           - require winner.merge_count < LARGE_CLUSTER_MERGE_LIMIT (5)
      4. Pick a winner: higher confidence_score, tie-break older
         created_at. Fold loser into winner via the existing
         ``merge_duplicate`` helper (re-uses the evidence-chain audit
         entry and the MemoryTag re-sync logic).
      5. Mark loser DEPRECATED and create a ``semantic_dup_of`` edge
         pointing loser → winner so the relationship is auditable.

    Cap: ``SEMANTIC_DEDUP_MAX_MERGES_PER_CYCLE`` (100). Anything beyond
    that gets folded on subsequent nightly runs. Keeps wall-clock bounded
    on corpora that just imported a giant pack with many overlaps.

    Returns ``{"merged": N, "skipped_no_embedding": N, "scanned_pairs": N}``.
    """
    stats = {
        "merged": 0,
        "skipped_no_embedding": 0,
        "scanned_pairs": 0,
        "digest": [],
    }

    try:
        import numpy as np
    except ImportError:
        logger.debug("semantic_dedup: numpy missing, skipping pass")
        return stats

    from memee.engine.search import _embedded_corpus_matrix

    corpus = _embedded_corpus_matrix(session)
    if corpus is None:
        return stats

    ids = corpus["ids"]
    matrix = corpus["matrix"]  # shape (N, dim)
    row_norms = corpus["row_norms"]
    type_array = corpus["type_array"]
    maturity_array = corpus["maturity_array"]
    n = len(ids)
    if n < 2:
        return stats

    # Cosine similarity = (M @ Mᵀ) / (‖row_i‖ · ‖row_j‖). One matmul; the
    # whole thing fits easily in float32 up to ~10k memories (10k×10k×4B ≈ 400 MB
    # before we mask) — well above any realistic single-org corpus.
    sim = (matrix @ matrix.T) / (row_norms[:, None] * row_norms[None, :])

    threshold = _semantic_dedup_threshold()

    # Upper triangle only (i<j), threshold mask.
    iu, ju = np.where(np.triu(sim >= threshold, k=1))
    stats["scanned_pairs"] = int(len(iu))
    if stats["scanned_pairs"] == 0:
        return stats

    # Pre-filter using cached type / maturity arrays — same-type AND both
    # non-deprecated. Avoids loading Memory rows for pairs we'll throw out.
    deprecated_val = MaturityLevel.DEPRECATED.value
    same_type = type_array[iu] == type_array[ju]
    both_live = (
        (maturity_array[iu] != deprecated_val)
        & (maturity_array[ju] != deprecated_val)
    )
    keep = same_type & both_live
    iu = iu[keep]
    ju = ju[keep]
    if len(iu) == 0:
        return stats

    # Walk candidate pairs in descending similarity so the most-confident
    # merges happen first and downstream pairs get a chance to skip cluster-
    # capped winners cleanly.
    sims_for_pairs = sim[iu, ju]
    order = np.argsort(-sims_for_pairs)
    iu = iu[order]
    ju = ju[order]
    sims_for_pairs = sims_for_pairs[order]

    existing_edges = _existing_edge_types(session)

    # Hydrate Memory rows we'll actually need. Build the id set from the
    # filtered pair lists so we don't fetch the whole corpus.
    needed_ids = {ids[i] for i in iu} | {ids[j] for j in ju}
    # v2.4.21: dropping staged rows here (rather than from the embedding
    # matrix) means a staged/active pair simply never resolves both
    # sides, so the merge is skipped — a staged body can't be folded into
    # a live memory before anyone has approved it.
    rows = _own(
        session.query(Memory).filter(Memory.id.in_(needed_ids))
    ).all()
    by_id: dict[str, Memory] = {m.id: m for m in rows}

    # Track ids we already folded — skip them as either side of further pairs.
    folded: set[str] = set()

    from memee.engine.quality_gate import (
        LARGE_CLUSTER_MERGE_LIMIT,
        merge_duplicate,
    )
    from memee.engine.quality_gate import _forbids
    from memee.storage.projects import merge_crosses_projects

    for idx in range(len(iu)):
        if stats["merged"] >= SEMANTIC_DEDUP_MAX_MERGES_PER_CYCLE:
            break

        a_id = ids[int(iu[idx])]
        b_id = ids[int(ju[idx])]
        if a_id in folded or b_id in folded:
            continue
        a = by_id.get(a_id)
        b = by_id.get(b_id)
        if a is None or b is None:
            continue

        # Skip pairs that already have ANY edge in either direction —
        # depends_on, supersedes, contradicts, supports, related_to. The
        # graph already encodes a relationship and we don't want to
        # quietly collapse something the contradictions or supersession
        # passes flagged for human review.
        if (a.id, b.id) in existing_edges or (b.id, a.id) in existing_edges:
            continue
        if merge_crosses_projects(a, b) or _forbids(a.title) != _forbids(b.title):
            continue

        # Tag overlap gate. Two pieces of canon about the same topic
        # should share most of their tags; if they don't, the embedding
        # similarity is probably picking up shared phrasing rather than
        # shared meaning (e.g. two unrelated patterns that both use the
        # word "always").
        #
        # The gate itself runs on ``_semantic_tags`` (lowercased, bookkeeping
        # tags dropped) — a raw case-sensitive comparison silently missed a
        # real cross-language duplicate pair tagged ``["godot", "ui", …]`` vs
        # ``["Godot", "UI", …]`` (0.14 overlap instead of the true ~0.7), and
        # without dropping ``import``/``claude``/… two unrelated import rows
        # could clear the gate on shared provenance alone. ``new_tags`` below
        # still unions the *raw* tag sets — the merge itself must not lose a
        # memory's real tags or its provenance trail, only the overlap
        # decision needs the topical view.
        a_tags = set(a.tags or [])
        b_tags = set(b.tags or [])
        if not a_tags or not b_tags:
            continue
        a_topical, b_topical = _semantic_tags(a), _semantic_tags(b)
        if not a_topical or not b_topical:
            continue
        overlap = len(a_topical & b_topical) / max(len(a_topical | b_topical), 1)
        if overlap < SEMANTIC_DEDUP_TAG_OVERLAP_MIN:
            continue

        # Winner: higher confidence; tie-break = older (more validated).
        if (a.confidence_score or 0.0) != (b.confidence_score or 0.0):
            winner, loser = (
                (a, b) if (a.confidence_score or 0.0) > (b.confidence_score or 0.0)
                else (b, a)
            )
        else:
            winner, loser = (a, b) if (a.created_at or utcnow()) <= (b.created_at or utcnow()) else (b, a)

        if int(winner.merge_count or 0) >= LARGE_CLUSTER_MERGE_LIMIT:
            # The cluster-size gate exists for the same reason as in
            # quality_gate: runaway merging hides genuinely-distinct
            # memories under one bloated entry. Skip and let an operator
            # split the cluster if needed.
            continue

        similarity = float(sims_for_pairs[idx])
        # v2.3.3 atomicity fix: pass commit=False so dream's
        # BEGIN EXCLUSIVE stays atomic. The default merge_duplicate
        # commit() would land partial state mid-cycle.
        merge_duplicate(
            session,
            winner,
            loser.content or "",
            new_tags=list(b_tags if loser is b else a_tags),
            new_title=loser.title,
            similarity=similarity,
            commit=False,
        )

        # Deprecate the loser and link it to the winner with a typed edge
        # so an operator running `memee why` later can trace the merge.
        loser.maturity = MaturityLevel.DEPRECATED.value
        loser.deprecated_reason = f"Merged into {winner.id[:8]}"
        session.add(
            MemoryConnection(
                source_id=loser.id,
                target_id=winner.id,
                relationship_type="semantic_dup_of",
                strength=similarity,
            )
        )
        folded.add(loser.id)
        stats["merged"] += 1
        stats["digest"].append(
            f"SEMANTIC_DUP: '{loser.title}' folded into '{winner.title}' "
            f"(cos={similarity:.3f})"
        )

    session.flush()
    return stats


def _llm_dedup_pass(session: Session) -> dict:
    """Nightly LLM-judge pass over the semantic-dedup grey band.

    Thin wrapper over ``engine.dedup_judge.run_memory_dedup_judge`` — off by
    default (``MEMEE_DREAM_LLM=1`` required, see ``dedup_judge.
    dream_llm_dedup_enabled``), and the judge itself already degrades safely
    (a single reachability probe skips the whole pass rather than timing out
    per pair), so this wrapper only turns the result into dream's
    stats/digest shape. Every verdict is committed before the next question, so no write
    lock is held while the model thinks.
    """
    stats = {"merged": 0, "judged": 0, "digest": []}

    from memee.engine.dedup_judge import dream_llm_dedup_enabled

    if not dream_llm_dedup_enabled():
        return stats

    from memee.engine.dedup_judge import run_memory_dedup_judge

    result = run_memory_dedup_judge(session, apply=True)

    stats["merged"] = result["merged"]
    stats["judged"] = result["judged"]
    if result.get("endpoint_unreachable"):
        stats["digest"].append(
            "LLM_DEDUP: endpoint unreachable this cycle — grey-band pairs "
            "left unresolved, will retry next dream run"
        )
    for p in result["pairs"]:
        if p.get("skipped"):
            continue
        stats["digest"].append(
            f"LLM_DEDUP: '{p['loser_title']}' folded into '{p['winner_title']}' "
            f"(cos={p['cosine']:.3f}, judge=same)"
        )
    return stats


def _find_contradictions(session: Session) -> list[dict]:
    """Find memories that contradict each other.

    R10 perf: replaced the ``session.get()`` per edge (2N round-trips) with
    a single ``IN`` lookup over all unique ids referenced by the contradicts
    edges. At a corpus with 200 contradicts edges the old shape was 401
    queries; the new shape is 2 (the edge fetch + one batched memory load).
    """
    contradictions = []

    conns = (
        session.query(MemoryConnection)
        .filter(MemoryConnection.relationship_type == "contradicts")
        .all()
    )
    if not conns:
        return contradictions

    ids = {c.source_id for c in conns} | {c.target_id for c in conns}
    by_id = {
        m.id: m
        for m in session.query(Memory).filter(Memory.id.in_(ids)).all()
    }

    for conn in conns:
        m_a = by_id.get(conn.source_id)
        m_b = by_id.get(conn.target_id)
        if m_a and m_b:
            contradictions.append({
                "memory_a_id": m_a.id,
                "memory_a_title": m_a.title,
                "memory_a_confidence": m_a.confidence_score,
                "memory_b_id": m_b.id,
                "memory_b_title": m_b.title,
                "memory_b_confidence": m_b.confidence_score,
            })

    return contradictions


def _count_well_connected_memories(session: Session) -> int:
    """Count (never mutate) memories with 2+ high-confidence neighbors.

    v2.4.23 fix: this pass used to add
    ``0.02 * avg_neighbor_confidence * len_factor`` straight onto
    ``memory.confidence_score`` — a direct mutation that bypassed the
    Beta posterior (``alpha``/``beta``) entirely. Two compounding effects
    made that worse than a simple "confidence creeps up" bug:

    1. ``confidence_score`` is supposed to be *derived* from the posterior
       (``alpha / (alpha + beta)``, see ``confidence._posterior_mean``),
       never assigned directly. Every legitimate write path honours that;
       this was the one exception.
    2. ``confidence._backfill_alpha_beta`` re-seeds ``alpha``/``beta`` from
       whatever ``confidence_score`` currently holds whenever a memory has
       no counted evidence (``alpha + beta`` still at the ``_PRIOR_PSEUDO_COUNT``
       seed). Every nightly boost nudged ``confidence_score`` up with zero
       evidence attached, and the next validate/invalidate/evaluate call on
       that memory silently laundered the inflated number into ``alpha``/
       ``beta`` as if it were real evidence — reaching ``alpha≈1.98,
       beta≈0.02`` (confidence 0.99) for memories with zero validations or
       applications, which is exactly what the ``recalibrate`` repair
       command targets.

    A dense neighbourhood of confident memories is a real signal — it just
    isn't *validation* evidence, so it must never touch confidence/alpha/
    beta. Nothing in ``router.py``/``search.py`` currently reads a
    connectivity signal (checked 2026-09), so this pass is now read-only:
    it reports how many hypothesis/tested memories sit in a well-connected
    neighbourhood (``stats['well_connected']`` in the dream digest) without
    writing anything. If a future ranking signal wants this, it belongs on
    its own column or as a search-time boost — never folded into the
    Bayesian posterior.

    R10 perf note (unchanged): was 1 + 2*E queries (edge fetch + ``session.get``
    per neighbor × every hypothesis/tested memory). Reshaped to 3 queries —
    pull all relevant edges + all confidence rows once, then walk the
    in-memory adjacency. Empirically ~50× faster on 1k memories with 3k edges.
    """
    well_connected = 0
    memories = (
        session.query(Memory)
        .filter(
            Memory.maturity.in_([
                MaturityLevel.HYPOTHESIS.value,
                MaturityLevel.TESTED.value,
            ]),
        )
        .all()
    )
    if not memories:
        return 0

    target_ids = {m.id for m in memories}
    edges = (
        session.query(
            MemoryConnection.source_id,
            MemoryConnection.target_id,
            MemoryConnection.strength,
        )
        .filter(
            (MemoryConnection.source_id.in_(target_ids))
            | (MemoryConnection.target_id.in_(target_ids))
        )
        .all()
    )
    # Build adjacency: for each memory in our set, list of (neighbor_id, strength).
    adj: dict[str, list[tuple[str, float]]] = {mid: [] for mid in target_ids}
    neighbor_ids: set[str] = set()
    for src, tgt, strength in edges:
        s = float(strength or 0.0)
        if src in target_ids:
            adj[src].append((tgt, s))
            neighbor_ids.add(tgt)
        if tgt in target_ids and tgt != src:
            adj[tgt].append((src, s))
            neighbor_ids.add(src)

    if not neighbor_ids:
        return 0

    # One batched fetch for neighbor confidence. We only need conf, no full row.
    conf_rows = (
        session.query(Memory.id, Memory.confidence_score)
        .filter(Memory.id.in_(neighbor_ids))
        .all()
    )
    conf_by_id = {mid: (cs or 0.0) for mid, cs in conf_rows}

    for memory in memories:
        neighbor_confs = []
        for nid, strength in adj.get(memory.id, []):
            n_conf = conf_by_id.get(nid, 0.0)
            if n_conf > 0.45:
                neighbor_confs.append(n_conf * strength)

        if len(neighbor_confs) >= 2:
            # Informational only — see the docstring. No write to
            # confidence_score / alpha / beta happens here.
            well_connected += 1

    return well_connected


def _propose_promotions(session: Session) -> dict:
    """Find memories near promotion thresholds and push them over."""
    stats = {"proposed": 0, "applied": 0}

    # v2.4.21 staging: maturity is a claim about how much the org trusts
    # a memory. A staged row has not been shown to the org at all, so it
    # cannot accumulate the evidence promotion is supposed to reward —
    # letting it climb the ladder in the pen would mean a memory could
    # arrive as canon the moment it is committed.
    memories = _own(
        session.query(Memory).filter(
            Memory.maturity != MaturityLevel.DEPRECATED.value
        )
    ).all()

    for memory in memories:
        old_maturity = memory.maturity
        new_maturity = evaluate_maturity(memory)

        if new_maturity != old_maturity:
            stats["proposed"] += 1

            # Apply promotion if it's an upgrade (not deprecation from this path)
            maturity_order = [
                MaturityLevel.HYPOTHESIS.value,
                MaturityLevel.TESTED.value,
                MaturityLevel.VALIDATED.value,
                MaturityLevel.CANON.value,
            ]
            if (
                new_maturity in maturity_order
                and old_maturity in maturity_order
                and maturity_order.index(new_maturity) > maturity_order.index(old_maturity)
            ):
                memory.maturity = new_maturity
                stats["applied"] += 1
            elif new_maturity == MaturityLevel.DEPRECATED.value:
                memory.maturity = new_maturity
                memory.deprecated_at = utcnow()
                stats["applied"] += 1

    return stats


def _extract_meta_patterns(session: Session) -> list[str]:
    """Extract meta-patterns from organizational knowledge.

    Looks at tag frequency, anti-pattern clustering, etc.
    """
    meta = []

    # Most common anti-pattern tags
    anti_patterns = (
        session.query(Memory)
        .filter(Memory.type == MemoryType.ANTI_PATTERN.value)
        .all()
    )
    tag_counts: dict[str, int] = defaultdict(int)
    for ap in anti_patterns:
        for tag in (ap.tags or []):
            tag_counts[tag] += 1

    if tag_counts:
        top_tag = max(tag_counts, key=tag_counts.get)
        meta.append(
            f"Most common anti-pattern domain: '{top_tag}' "
            f"({tag_counts[top_tag]} anti-patterns)"
        )

    # Confidence distribution insight
    avg_conf = session.query(func.avg(Memory.confidence_score)).scalar() or 0
    if avg_conf < 0.5:
        meta.append(
            "Org confidence is below 0.5 — more validation needed across projects"
        )
    elif avg_conf > 0.7:
        meta.append(
            "Org confidence above 0.7 — knowledge base is maturing well"
        )

    # Stale knowledge ratio
    total = session.query(func.count(Memory.id)).scalar() or 1
    stale = (
        session.query(func.count(Memory.id))
        .filter(
            Memory.maturity == MaturityLevel.HYPOTHESIS.value,
            Memory.validation_count == 0,
        )
        .scalar()
    )
    stale_pct = stale / total * 100
    if stale_pct > 40:
        meta.append(
            f"High stale ratio: {stale_pct:.0f}% of memories never validated. "
            f"Consider focused validation sprints."
        )

    return meta


# ── Phase 5b: failure-driven revision (plan 4.x) ────────────────────────────

# Marker prepended to a revised body so a memory is only ever annotated once —
# a second dream run recognises its own banner and leaves the content alone
# (it may still degrade maturity again if the failure rate is still climbing).
_FAILURE_BANNER = "> ⚠ FAILING LESSON"

_FAILURE_MIN_INVALIDATIONS = 3
_FAILURE_MIN_RATIO = 0.5


def _degrade_one_step(maturity: str) -> str:
    """One rung down the maturity ladder (never straight to deprecated here)."""
    order = [
        MaturityLevel.CANON.value,
        MaturityLevel.VALIDATED.value,
        MaturityLevel.TESTED.value,
        MaturityLevel.HYPOTHESIS.value,
    ]
    try:
        i = order.index(maturity)
    except ValueError:
        return maturity
    return order[min(i + 1, len(order) - 1)]


def _failure_driven_revision(session: Session) -> dict:
    """Rewrite + degrade lessons whose application repeatedly fails.

    The lifecycle already *deprecates* memories with a very high invalidation
    ratio (> 0.6). This is the softer, earlier signal Recuris describes: a
    lesson that fails more often than it helps (invalidation ratio ≥ 0.5 over
    ≥ 3 invalidations) gets an explicit "this keeps failing" banner prepended
    to its body and its maturity knocked down one rung — a content revision,
    not just a confidence nudge. Conservative and idempotent: only
    lesson/pattern types, only once per body (the banner guards re-annotation).
    """
    stats = {"revised": 0, "digest": []}

    rows = _own(
        session.query(Memory).filter(
            Memory.type.in_([MemoryType.LESSON.value, MemoryType.PATTERN.value]),
            Memory.maturity != MaturityLevel.DEPRECATED.value,
            Memory.invalidation_count >= _FAILURE_MIN_INVALIDATIONS,
        )
    ).all()

    now = utcnow()
    for m in rows:
        inv = int(m.invalidation_count or 0)
        val = int(m.validation_count or 0)
        total = inv + val
        if total == 0:
            continue
        ratio = inv / total
        if ratio < _FAILURE_MIN_RATIO:
            continue
        if (m.content or "").startswith(_FAILURE_BANNER):
            continue  # already revised — don't stack banners

        banner = (
            f"{_FAILURE_BANNER} — this lesson has been invalidated {inv} of "
            f"{total} times in practice ({ratio:.0%}). Treat with caution and "
            f"verify before applying; it is a candidate for rewrite or "
            f"retirement.\n\n"
        )
        old_maturity = m.maturity
        m.content = banner + (m.content or "")
        m.maturity = _degrade_one_step(old_maturity)
        stats["revised"] += 1
        stats["digest"].append(
            f"FAILING LESSON revised: '{m.title}' "
            f"({old_maturity}→{m.maturity}, {ratio:.0%} invalidation)"
        )
        if old_maturity != m.maturity:
            from memee.storage.audit import ACTION_DEPRECATE, log_event
            log_event(session, ACTION_DEPRECATE, m)

    if stats["revised"]:
        session.flush()
    return stats


# ── Phase 5c: size discipline + auto-split (plan 4.5) ───────────────────────

MAX_CONTENT_BYTES_DEFAULT = 8 * 1024
# A parent must yield at least this many real sections to be worth splitting;
# below it, splitting a merely-long memory into one child buys nothing.
_MIN_SPLIT_SECTIONS = 2
# Never mint an unbounded fan of children from one runaway memory in a cycle.
_MAX_SPLIT_CHILDREN = 12
_SPLIT_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)


def _max_content_bytes() -> int:
    raw = os.environ.get("MEMEE_MAX_CONTENT_BYTES")
    if raw is None:
        return MAX_CONTENT_BYTES_DEFAULT
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return MAX_CONTENT_BYTES_DEFAULT
    return val if val > 0 else MAX_CONTENT_BYTES_DEFAULT


def _split_sections(content: str) -> list[tuple[str, str]]:
    """Split a body into ``(heading, section_text)`` chunks.

    Prefers markdown headings (the shape our own 4.3 structured merge writes).
    Falls back to blank-line-delimited paragraphs when there are no headings,
    so an append-grown "Also: … Also: …" memory still splits sensibly.
    """
    content = content or ""
    matches = list(_SPLIT_HEADING_RE.finditer(content))
    sections: list[tuple[str, str]] = []
    if matches:
        # Preamble before the first heading, if any, is its own section.
        if matches[0].start() > 0:
            pre = content[: matches[0].start()].strip()
            if pre:
                sections.append(("Overview", pre))
        for i, mobj in enumerate(matches):
            start = mobj.start()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(content)
            block = content[start:end].strip()
            if not block:
                continue
            # Heading text = first line without the leading #'s.
            first_line, _, rest = block.partition("\n")
            heading = _SPLIT_HEADING_RE.sub("", first_line).strip() or f"Part {i + 1}"
            sections.append((heading, rest.strip() or block))
        return sections

    # No headings — chunk by blank-line paragraphs.
    paras = [p.strip() for p in re.split(r"\n\s*\n", content) if p.strip()]
    return [(f"Part {i + 1}", p) for i, p in enumerate(paras)]


def _pack_sections(
    sections: list[tuple[str, str]], cap: int
) -> list[tuple[str, str]]:
    """Coalesce many small sections into as few cap-bounded children as needed.

    Splitting one child per heading turns a memory with a dozen short headings
    into a dozen near-empty fragments (some a few bytes). Instead, greedily
    pack consecutive sections into a child until the next one would push it past
    ``cap`` bytes, so every child is substantial. Headings are preserved inside
    the packed body as ``## heading`` so nothing is lost. A single oversized
    section still stands alone.
    """
    def _render(heading: str, body: str) -> str:
        h = (heading or "").strip()
        b = (body or "").strip()
        if h and h.lower() not in ("overview",) and not h.startswith("Part "):
            return f"## {h}\n{b}" if b else f"## {h}"
        return b

    packed: list[tuple[str, str]] = []
    buf: list[tuple[str, str]] = []
    buf_bytes = 0
    for heading, body in sections:
        piece = _render(heading, body)
        pbytes = len(piece.encode("utf-8"))
        if buf and buf_bytes + pbytes > cap:
            head = buf[0][0]
            packed.append((head, "\n\n".join(_render(h, b) for h, b in buf)))
            buf, buf_bytes = [], 0
        buf.append((heading, body))
        buf_bytes += pbytes + 2
    if buf:
        head = buf[0][0]
        packed.append((head, "\n\n".join(_render(h, b) for h, b in buf)))
    return packed


def _split_oversized_memories(session: Session) -> dict:
    """Split memories past the byte cap into ``part_of`` children.

    The parent is rewritten into a short index that links its children by id;
    each child is a fresh Memory carrying one section, linked back with a
    ``part_of`` MemoryConnection (source=parent, target=child). Findability is
    preserved in both directions: children of a parent = edges from source,
    parent of a child = edge into target. Conservative: only splits when a
    memory both exceeds the cap and yields ≥ 2 sections.
    """
    from memee.provenance import stamp
    from memee.engine.tag_index import sync_memory_tags

    stats = {"split": 0, "digest": []}
    cap = _max_content_bytes()

    candidates = _own(
        session.query(Memory).filter(
            Memory.maturity != MaturityLevel.DEPRECATED.value,
        )
    ).all()

    from memee.plugins import check_write_allowed

    for parent in candidates:
        content = parent.content or ""
        if len(content.encode("utf-8")) <= cap:
            continue
        # Already an index for children we made earlier? Skip.
        if parent.content and parent.content.lstrip().startswith("Split into "):
            continue
        # F4: don't manufacture more forbidden rows — if the parent's realm is
        # disallowed by the brain policy (a legacy/import personal row on a Pro
        # personal-OFF brain), leave it whole rather than spawn children.
        _ok, _ = check_write_allowed(parent, session)
        if not _ok:
            continue

        sections = _pack_sections(_split_sections(content), cap)
        if len(sections) < _MIN_SPLIT_SECTIONS:
            # Packs down to a single cap-bounded chunk — not worth splitting.
            continue
        sections = sections[:_MAX_SPLIT_CHILDREN]

        child_ids: list[tuple[str, str]] = []
        for n, (heading, body) in enumerate(sections, start=1):
            if not body.strip():
                continue
            child_title = f"{parent.title} — part {n}: {heading}"[:500]
            child = Memory(
                type=parent.type,
                title=child_title,
                content=body,
                tags=list(parent.tags or []),
                maturity=parent.maturity,
                confidence_score=parent.confidence_score,
                source_type=parent.source_type,
                quality_score=parent.quality_score,
                organization_id=parent.organization_id,
                scope=parent.scope,
                # A chunk of a personal/confidential memory is just as private —
                # inherit, never re-classify from a partial body that may not
                # carry the marker the parent did.
                realm=parent.realm,
                sensitivity=parent.sensitivity,
            )
            stamp(child, default_agent="dream-split")
            session.add(child)
            session.flush()
            sync_memory_tags(session, child)
            session.add(MemoryConnection(
                source_id=parent.id,
                target_id=child.id,
                relationship_type="part_of",
                strength=1.0,
            ))
            child_ids.append((child.id, heading))

        if not child_ids:
            continue

        index_lines = [
            f"Split into {len(child_ids)} parts (exceeded {cap} bytes):",
            "",
        ]
        for cid, heading in child_ids:
            index_lines.append(f"- {heading} → [mem:{cid[:8]}]")
        parent.content = "\n".join(index_lines)
        # Audit the body rewrite: the parent's full body is replaced by a
        # navigable index. `memee audit --memory <hash>` must show this edit,
        # with the before/after hash proving what changed.
        from memee.storage.audit import ACTION_EDIT, content_hash, log_event
        log_event(
            session, ACTION_EDIT, parent,
            before_hash=content_hash(content), actor_agent="dream-split",
        )
        session.flush()

        stats["split"] += 1
        stats["digest"].append(
            f"SPLIT: '{parent.title}' → {len(child_ids)} part_of children"
        )

    if stats["split"]:
        session.flush()
    return stats


def _decompose_consolidated(session: Session) -> dict:
    """Decompose consolidated import blobs into atomic ``part_of`` children.

    Thin dream wrapper over :func:`memee.engine.decompose.decompose_all`; the
    engine already scopes to the active brain's circulating rows, isolates
    each blob in a SAVEPOINT and skips ``index`` parents, so the pass is
    idempotent — run 2 finds nothing left to split. The local LLM is used only
    when ``MEMEE_DREAM_LLM=1``; otherwise the heuristic splitter runs.
    """
    from memee.engine.decompose import decompose_all, dream_llm_enabled

    summary = decompose_all(session, use_llm=dream_llm_enabled(), commit=True)
    return {
        "decomposed": summary.decomposed,
        "children": summary.minted,
        "digest": summary.digest(),
    }


# ── Phase 5d: quality refinement (honest re-score + review flag) ─────────────

# Below this heuristic quality (1–5) a memory is worth a human look: flagged
# with the ``needs-review`` tag so the app/CLI can surface it. Env-tunable.
QUALITY_REVIEW_FLOOR_DEFAULT = 2.5
NEEDS_REVIEW_TAG = "needs-review"


def _quality_review_floor() -> float:
    raw = os.environ.get("MEMEE_QUALITY_REVIEW_FLOOR")
    if raw is None:
        return QUALITY_REVIEW_FLOOR_DEFAULT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return QUALITY_REVIEW_FLOOR_DEFAULT
    return val if 0 < val <= 5 else QUALITY_REVIEW_FLOOR_DEFAULT


def _refine_quality(session: Session) -> dict:
    """Re-score every active memory honestly and flag the weak ones.

    Quality is scored at write time, but a memory's usefulness can drift — a
    body grown by merges, an import fold that scored high on length alone — and
    older rows predate scoring changes. This pass recomputes the heuristic
    quality for all active memories (so search and the app see an honest
    number), then keeps a ``needs-review`` tag in sync with the review floor:
    added when a memory scores below it, removed when it recovers. It rewrites
    no content — flagging is reversible and leaves the human in control.
    Runs in every dream cycle, so it covers both a fresh import and the drift
    of normal work.
    """
    from memee.engine.quality_gate import _assess_quality
    from memee.engine.tag_index import sync_memory_tags

    stats = {"rescored": 0, "flagged": 0, "unflagged": 0, "digest": []}
    floor = _quality_review_floor()

    memories = _scoped(
        session.query(Memory).filter(
            Memory.maturity != MaturityLevel.DEPRECATED.value,
        )
    ).all()

    for mem in memories:
        tags = list(mem.tags or [])
        q = _assess_quality(mem.title or "", mem.content or "", tags)
        if mem.quality_score != q:
            mem.quality_score = q
            stats["rescored"] += 1

        has_flag = NEEDS_REVIEW_TAG in tags
        if q < floor and not has_flag:
            mem.tags = tags + [NEEDS_REVIEW_TAG]
            sync_memory_tags(session, mem)
            stats["flagged"] += 1
            stats["digest"].append(
                f"REVIEW: '{mem.title}' q={q:.1f} < {floor:.1f}"
            )
        elif q >= floor and has_flag:
            mem.tags = [t for t in tags if t != NEEDS_REVIEW_TAG]
            sync_memory_tags(session, mem)
            stats["unflagged"] += 1

    if stats["rescored"] or stats["flagged"] or stats["unflagged"]:
        session.flush()
    return stats


# ── Phase 5e: usage decay — surfaced-but-passed-over memories drift down ─────

# A memory must be passed over at least this many times (surfaced in a search
# whose accepted result was a DIFFERENT memory) before it earns a decay, and
# never once chosen in the window. Only fires on real "seen and rejected"
# evidence, so mere absence of feedback never demotes anything.
_DECAY_MIN_PASSOVERS = 3
_DECAY_MAX_PER_CYCLE = 50
_DECAY_WINDOW_DAYS = 14


def _decay_passed_over(session: Session) -> dict:
    """Soft-decay memories that were surfaced but consistently passed over.

    The down-side of usage→confidence: for searches in the window that DID end
    in an acceptance, every other candidate in that search's ranking snapshot
    was "seen and not chosen". A memory passed over ``_DECAY_MIN_PASSOVERS`` times
    and never chosen drifts confidence down (``soft_invalidate``) — so an
    ignored memory fades from briefings instead of cluttering them. Canon and
    deprecated rows are left alone; the cap bounds churn per cycle.
    """
    from collections import defaultdict
    from datetime import datetime, timedelta, timezone

    from memee.engine.confidence import soft_invalidate
    from memee.storage.models import SearchEvent, SearchRankingSnapshot

    stats = {"decayed": 0, "digest": []}
    cutoff = datetime.now(timezone.utc) - timedelta(days=_DECAY_WINDOW_DAYS)

    accepted = session.query(
        SearchEvent.id, SearchEvent.accepted_memory_id
    ).filter(
        SearchEvent.created_at >= cutoff,
        SearchEvent.accepted_memory_id.isnot(None),
    ).all()
    if not accepted:
        return stats
    accepted_by_event = {eid: mid for eid, mid in accepted}

    passed_over: dict[str, int] = defaultdict(int)
    chosen: dict[str, int] = defaultdict(int)
    event_ids = list(accepted_by_event)
    # Chunk the IN() so a big window doesn't blow the SQLite variable limit.
    for i in range(0, len(event_ids), 500):
        chunk = event_ids[i:i + 500]
        for eid, mid in session.query(
            SearchRankingSnapshot.event_id, SearchRankingSnapshot.memory_id
        ).filter(SearchRankingSnapshot.event_id.in_(chunk)).all():
            if mid == accepted_by_event.get(eid):
                chosen[mid] += 1
            else:
                passed_over[mid] += 1

    victims = [
        mid for mid, n in passed_over.items()
        if n >= _DECAY_MIN_PASSOVERS and chosen.get(mid, 0) == 0
    ]
    if not victims:
        return stats

    decayed_ids: list[str] = []
    for mid in victims[:_DECAY_MAX_PER_CYCLE]:
        mem = session.get(Memory, mid)
        if mem is None:
            continue
        if mem.maturity in (MaturityLevel.DEPRECATED.value, MaturityLevel.CANON.value):
            continue
        before = mem.confidence_score
        soft_invalidate(mem)
        decayed_ids.append(mid)
        stats["decayed"] += 1
        stats["digest"].append(
            f"DECAY: '{mem.title}' passed over {passed_over[mid]}× "
            f"→ conf {before:.2f}→{mem.confidence_score:.2f}"
        )

    # Consume the pass-over evidence: delete the snapshot rows that fed this
    # decay so a later nightly run does not re-count the SAME pass-overs and
    # soft_invalidate the memory again (dream runs every night; without this the
    # 14-day window re-decayed a memory ~14×, the mirror-image of acceptance
    # learning, which teaches exactly once). Fresh pass-overs will accumulate
    # new snapshots and can decay it again — once per accumulation, as intended.
    for mid in decayed_ids:
        for i in range(0, len(event_ids), 500):
            chunk = event_ids[i:i + 500]
            session.query(SearchRankingSnapshot).filter(
                SearchRankingSnapshot.memory_id == mid,
                SearchRankingSnapshot.event_id.in_(chunk),
            ).delete(synchronize_session=False)

    if stats["decayed"]:
        session.flush()
    return stats


# ── Phase 5f: chronically ineffective warnings ───────────────────────────────

INEFFECTIVE_TAG = "ineffective-warning"
# ``warning_ineffective`` events (warning "violated", task succeeded) needed
# before a warning is considered chronically ineffective. Env-tunable; 0 turns
# the pass off.
_INEFFECTIVE_MIN_DEFAULT = 5


def _ineffective_min() -> int:
    raw = os.environ.get("MEMEE_INEFFECTIVE_WARNING_MIN")
    if raw is None:
        return _INEFFECTIVE_MIN_DEFAULT
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return _INEFFECTIVE_MIN_DEFAULT


def _flag_ineffective_warnings(session: Session) -> dict:
    """Demote and flag anti-patterns that are violated again and again with
    no consequence.

    Evidence: >= ``MEMEE_INEFFECTIVE_WARNING_MIN`` (default 5)
    ``warning_ineffective`` impact events, and NO ``mistake_made`` (a violation
    that really hurt) or ``mistake_avoided`` (the warning steered an agent)
    event. Such a warning is either mis-matching diffs (a false-positive
    detector) or describing a risk that does not bite — both deserve a human
    look, and neither deserves to keep ranking as if it were proven.

    Action, once per flagging: ``soft_invalidate`` (one full β step — less
    confidence, so it ranks lower in search and briefings) plus an
    ``ineffective-warning`` tag as the review marker and the idempotency
    guard (a flagged row is never demoted twice). The row is kept, content
    untouched. When a ``mistake_made``/``mistake_avoided`` event later shows
    the warning matters, the tag is lifted (confidence is left to recover
    through normal validation).
    """
    from memee.engine.confidence import soft_invalidate
    from memee.engine.impact import ImpactEvent, ImpactType
    from memee.engine.tag_index import sync_memory_tags

    stats = {"flagged": 0, "unflagged": 0, "digest": []}
    threshold = _ineffective_min()
    if threshold <= 0:
        return stats

    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for mid, kind, n in (
        session.query(
            ImpactEvent.memory_id, ImpactEvent.impact_type, func.count(ImpactEvent.id)
        )
        .filter(
            ImpactEvent.impact_type.in_([
                ImpactType.WARNING_INEFFECTIVE.value,
                ImpactType.MISTAKE_MADE.value,
                ImpactType.MISTAKE_AVOIDED.value,
            ])
        )
        .group_by(ImpactEvent.memory_id, ImpactEvent.impact_type)
        .all()
    ):
        counts[mid][kind] = n

    if not counts:
        return stats

    rows = _scoped(
        session.query(Memory).filter(
            Memory.type == MemoryType.ANTI_PATTERN.value,
            Memory.maturity != MaturityLevel.DEPRECATED.value,
            Memory.id.in_(list(counts)),
        )
    ).all()

    for mem in rows:
        c = counts[mem.id]
        ineffective = c.get(ImpactType.WARNING_INEFFECTIVE.value, 0)
        mattered = (
            c.get(ImpactType.MISTAKE_MADE.value, 0)
            + c.get(ImpactType.MISTAKE_AVOIDED.value, 0)
        )
        tags = list(mem.tags or [])
        flagged = INEFFECTIVE_TAG in tags

        if ineffective >= threshold and not mattered and not flagged:
            before = mem.confidence_score
            soft_invalidate(mem, weight=1.0)
            mem.tags = tags + [INEFFECTIVE_TAG]
            sync_memory_tags(session, mem)
            stats["flagged"] += 1
            stats["digest"].append(
                f"INEFFECTIVE: '{mem.title}' violated {ineffective}\u00d7, "
                f"never a mistake \u2192 conf {before:.2f}\u2192"
                f"{mem.confidence_score:.2f}, flagged for review"
            )
        elif flagged and mattered:
            mem.tags = [t for t in tags if t != INEFFECTIVE_TAG]
            sync_memory_tags(session, mem)
            stats["unflagged"] += 1

    if stats["flagged"] or stats["unflagged"]:
        session.flush()
    return stats
