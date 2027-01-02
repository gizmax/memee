"""LLM judge for the semantic-dedup grey band (memories + profile facts).

Fixed-threshold cosine dedup is precise at the extremes: at or above
``dream.SEMANTIC_DEDUP_THRESHOLD_DEFAULT`` (0.92) a pair is confidently the
same fact and gets auto-merged; well below it (< ~0.70) it's confidently
unrelated. The band in between is genuinely ambiguous — a real, verified
example: the Czech/English pair

    "Godot UI: změna velikosti okna sama neověřuje kompaktní layout"
    "Godot compact screenshot must change logical content size to test
     responsive UI"

sits at cosine 0.736 (a real cross-language duplicate the fixed threshold
misses), while lowering the fixed threshold to catch it also pulled in an
unrelated pair at 0.915 (a false positive). No single cosine cutoff separates
these two cases — the content has to actually be read.

This module asks a local LLM to do that reading, one pair at a time,
language-independent, reusing the same OpenAI-compatible endpoint and
JSON-tolerant parsing as :mod:`engine.llm_extract` (oMLX / Ornith — endpoint
config lives in ``memee.config.settings.llm_*``, see that module's
``resolve_api_key`` for the ``~/.omlx/settings.json`` fallback). Design
constraints mirrored from ``llm_extract``:

* **Never crash the caller.** Any endpoint failure (unreachable, timeout,
  garbage reply) returns ``None`` for that pair — the caller skips it and
  tries again next time. A nightly dream cycle must never fail because a GPU
  job queue happened to have the backend stopped mid-job.
* **Ask once.** A "different" (and a "same") verdict is cached in the
  ``dedup_judgements`` table (:class:`memee.storage.models.DedupJudgement`)
  so the same ambiguous pair isn't re-asked every night or every CLI run.
* **Precision over recall on the merge itself.** A "same" verdict routes
  through the exact same ``merge_duplicate`` machinery the fixed-threshold
  passes use (audit-logged, evidence-chain entry, keeps the higher-confidence
  / older side), never a bespoke merge path.
"""

from __future__ import annotations

import logging
import os

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

_TRUTHY = {"1", "true", "yes", "on"}

# ── Grey-band bounds, env-tunable ───────────────────────────────────────────
#
# LOW mirrors the real Godot pair's cosine (0.736) with headroom; HIGH
# mirrors dream.SEMANTIC_DEDUP_THRESHOLD_DEFAULT — above it the fixed
# threshold already merges the pair, so asking the judge would be redundant.
JUDGE_LOW_DEFAULT = 0.70
JUDGE_HIGH_DEFAULT = 0.92

# Bound the per-run cost: each unresolved pair is one LLM round trip (with
# llm_extract.chat_completion's own retries/timeout). Mirrors
# dream.SEMANTIC_DEDUP_MAX_MERGES_PER_CYCLE's "the rest gets picked up next
# cycle" shape.
MAX_PAIRS_DEFAULT = 30


def judge_low_threshold() -> float:
    raw = os.environ.get("MEMEE_DEDUP_JUDGE_LOW")
    if raw is None:
        return JUDGE_LOW_DEFAULT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return JUDGE_LOW_DEFAULT
    return val if 0.0 <= val < 1.0 else JUDGE_LOW_DEFAULT


def judge_high_threshold() -> float:
    raw = os.environ.get("MEMEE_DEDUP_JUDGE_HIGH")
    if raw is None:
        return JUDGE_HIGH_DEFAULT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return JUDGE_HIGH_DEFAULT
    return val if 0.0 < val <= 1.0 else JUDGE_HIGH_DEFAULT


def _max_pairs(explicit: int | None = None) -> int:
    if explicit is not None:
        return max(0, explicit)
    raw = os.environ.get("MEMEE_DEDUP_JUDGE_MAX_PAIRS")
    if raw is None:
        return MAX_PAIRS_DEFAULT
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return MAX_PAIRS_DEFAULT
    return val if val >= 0 else MAX_PAIRS_DEFAULT


# ── The judge call itself ───────────────────────────────────────────────────

_JUDGE_SYSTEM = (
    "You judge whether two entries from a personal work-memory system state "
    "THE SAME lesson, fact or decision, or two DIFFERENT ones. The entries "
    "may be written in different languages (e.g. one in Czech, one in "
    "English) or use completely different words — judge by MEANING, not by "
    "shared vocabulary. Two entries about the same general topic but with a "
    "different concrete claim (different threshold, different tool, "
    "different conclusion) are DIFFERENT.\n\n"
    "Respond ONLY with a single JSON object, no prose, no markdown fences:\n"
    '{"same": true or false}'
)


def build_judge_messages(text_a: str, text_b: str) -> list[dict]:
    user = (
        "Entry A:\n"
        f"{(text_a or '').strip()[:1500]}\n\n"
        "Entry B:\n"
        f"{(text_b or '').strip()[:1500]}\n\n"
        "Do these state the same lesson/fact/decision?"
    )
    return [
        {"role": "system", "content": _JUDGE_SYSTEM},
        {"role": "user", "content": user},
    ]


def judge_pair(
    text_a: str,
    text_b: str,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
) -> bool | None:
    """Ask the local LLM whether two texts state the same thing.

    Returns ``True`` (same), ``False`` (different), or ``None`` on ANY
    failure — endpoint unreachable, timeout, unparseable reply. Never raises.
    """
    from memee.engine.llm_extract import LLMError, chat_completion, extract_json

    try:
        messages = build_judge_messages(text_a, text_b)
        reply = chat_completion(
            messages, base_url=base_url, api_key=api_key, model=model,
            timeout=timeout, retries=1,
        )
    except LLMError as exc:
        logger.info("dedup judge: endpoint failure (%s)", exc)
        return None
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("dedup judge: unexpected failure (%s)", exc)
        return None

    raw = extract_json(reply)
    if raw is None:
        logger.info("dedup judge: no JSON object in reply")
        return None
    val = raw.get("same")
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in ("true", "yes", "same", "1")
    return None


def endpoint_reachable(*, base_url: str | None = None, model: str | None = None) -> bool:
    """Cheap liveness probe, reused before asking about a whole batch of pairs.

    A shared GPU box may stop its model server for another job
    (and restart it after) — a single probe
    up front means an unreachable endpoint costs one short timeout instead of
    one per candidate pair.
    """
    from memee.engine.llm_extract import health_check

    return health_check(base_url=base_url, model=model)


# ── Verdict cache (dedup_judgements) ────────────────────────────────────────


def _pair_key(id_a: str, id_b: str) -> tuple[str, str]:
    return (id_a, id_b) if id_a <= id_b else (id_b, id_a)


def get_cached_verdict(session: Session, kind: str, id_a: str, id_b: str) -> str | None:
    """The cached verdict for this pair, or ``None`` if never judged."""
    from memee.storage.models import DedupJudgement

    x, y = _pair_key(id_a, id_b)
    row = (
        session.query(DedupJudgement)
        .filter(
            DedupJudgement.kind == kind,
            DedupJudgement.id_a == x,
            DedupJudgement.id_b == y,
        )
        .first()
    )
    return row.verdict if row else None


def cache_verdict(
    session: Session,
    kind: str,
    id_a: str,
    id_b: str,
    verdict: str,
    score: float,
    *,
    commit: bool = True,
) -> None:
    """Persist (or update) the judge's verdict for this pair."""
    from memee.storage.models import DedupJudgement

    x, y = _pair_key(id_a, id_b)
    existing = (
        session.query(DedupJudgement)
        .filter(
            DedupJudgement.kind == kind,
            DedupJudgement.id_a == x,
            DedupJudgement.id_b == y,
        )
        .first()
    )
    if existing is not None:
        existing.verdict = verdict
        existing.score = score
    else:
        session.add(DedupJudgement(kind=kind, id_a=x, id_b=y, verdict=verdict, score=score))
    session.flush()
    if commit:
        session.commit()


# ── Memory grey-band pairs ───────────────────────────────────────────────────


def _memory_text(memory) -> str:
    title = (memory.title or "").strip()
    content = (memory.content or "")[:600].strip()
    return f"{title} — {content}" if content else title


def _memory_project_ids(session: Session, ids: set[str]) -> dict[str, set[str]]:
    from memee.storage.models import ProjectMemory

    if not ids:
        return {}
    rows = (
        session.query(ProjectMemory.memory_id, ProjectMemory.project_id)
        .filter(ProjectMemory.memory_id.in_(ids))
        .all()
    )
    out: dict[str, set[str]] = {}
    for mid, pid in rows:
        out.setdefault(mid, set()).add(pid)
    return out


def _pick_winner(a, b):
    """Higher confidence wins; tie-break = older. Mirrors
    ``dream._semantic_dedup_pass``'s winner selection exactly, so a judge
    merge and a fixed-threshold merge pick the "better" side the same way."""
    from memee.storage.models import utcnow

    conf_a = a.confidence_score or 0.0
    conf_b = b.confidence_score or 0.0
    if conf_a != conf_b:
        return (a, b) if conf_a > conf_b else (b, a)
    return (a, b) if (a.created_at or utcnow()) <= (b.created_at or utcnow()) else (b, a)


def find_grey_band_memory_pairs(
    session: Session, *, low: float | None = None, high: float | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Candidate ``{"a", "b", "cosine", "cached"}`` pairs for the judge.

    Mirrors ``dream._semantic_dedup_pass``'s all-pairs cosine matrix but
    targets the ambiguous middle band instead of the high-confidence merge
    threshold, and requires a topical-tag overlap OR a shared project — the
    same-subject signal that keeps the judge from being asked about two
    memories that merely embedded near each other on unrelated topics.
    Pairs already cached as ``"different"`` are dropped up front (already
    resolved, don't re-ask); pairs cached ``"same"`` are kept (so the caller
    can apply them without a fresh LLM call).
    """
    try:
        import numpy as np
    except ImportError:
        return []

    from memee.engine.dream import _existing_edge_types, _semantic_tags
    from memee.engine.search import _embedded_corpus_matrix
    from memee.storage.brains import active_brain
    from memee.storage.models import MaturityLevel, Memory
    from memee.storage.projects import merge_crosses_projects
    from memee.storage.staging import active_memories

    low = judge_low_threshold() if low is None else low
    high = judge_high_threshold() if high is None else high

    corpus = _embedded_corpus_matrix(session)
    if corpus is None:
        return []
    ids = corpus["ids"]
    matrix = corpus["matrix"]
    row_norms = corpus["row_norms"]
    type_array = corpus["type_array"]
    maturity_array = corpus["maturity_array"]
    n = len(ids)
    if n < 2:
        return []

    sim = (matrix @ matrix.T) / (row_norms[:, None] * row_norms[None, :])
    mask = (sim >= low) & (sim < high)
    iu, ju = np.where(np.triu(mask, k=1))
    if len(iu) == 0:
        return []

    deprecated_val = MaturityLevel.DEPRECATED.value
    same_type = type_array[iu] == type_array[ju]
    both_live = (
        (maturity_array[iu] != deprecated_val) & (maturity_array[ju] != deprecated_val)
    )
    keep = same_type & both_live
    iu, ju = iu[keep], ju[keep]
    if len(iu) == 0:
        return []

    sims = sim[iu, ju]
    order = np.argsort(-sims)
    iu, ju, sims = iu[order], ju[order], sims[order]

    needed_ids = {ids[int(i)] for i in iu} | {ids[int(j)] for j in ju}
    rows = (
        active_brain(active_memories(session.query(Memory).filter(Memory.id.in_(needed_ids))))
        .all()
    )
    by_id = {m.id: m for m in rows}
    proj_by_mem = _memory_project_ids(session, needed_ids)
    existing_edges = _existing_edge_types(session)

    cap = _max_pairs(limit)
    out: list[dict] = []
    for idx in range(len(iu)):
        if len(out) >= cap:
            break
        a_id, b_id = ids[int(iu[idx])], ids[int(ju[idx])]
        a, b = by_id.get(a_id), by_id.get(b_id)
        if a is None or b is None or "team" in (a.scope, b.scope):
            continue
        if (a.id, b.id) in existing_edges or (b.id, a.id) in existing_edges:
            continue
        a_tags, b_tags = _semantic_tags(a), _semantic_tags(b)
        tag_overlap = bool(a_tags & b_tags)
        same_project = bool(proj_by_mem.get(a.id, set()) & proj_by_mem.get(b.id, set()))
        if not (tag_overlap or same_project):
            continue
        if merge_crosses_projects(a, b):
            continue
        cached = get_cached_verdict(session, "memory", a.id, b.id)
        if cached == "different":
            continue
        out.append({"a": a, "b": b, "cosine": float(sims[idx]), "cached": cached})
    return out


def run_memory_dedup_judge(
    session: Session,
    *,
    apply: bool = False,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
    max_pairs: int | None = None,
    commit: bool = True,
) -> dict:
    """Judge the memory grey band and, with ``apply``, merge "same" verdicts.

    Dry-run by default (``apply=False``): reports what it would merge without
    writing. Never raises — an unreachable endpoint is reported in
    ``endpoint_unreachable`` and every candidate pair is simply left
    unresolved for next time.
    """
    stats = {
        "candidates": 0, "judged": 0, "same": 0, "different": 0, "merged": 0,
        "skipped_cached": 0, "endpoint_unreachable": False, "pairs": [],
    }
    pairs = find_grey_band_memory_pairs(session, limit=max_pairs)
    stats["candidates"] = len(pairs)
    if not pairs:
        return stats

    needs_ask = [p for p in pairs if p["cached"] is None]
    stats["skipped_cached"] = len(pairs) - len(needs_ask)

    if needs_ask and not endpoint_reachable(base_url=base_url, model=model):
        stats["endpoint_unreachable"] = True
        needs_ask = []

    combined = [(p, True) for p in needs_ask] + [
        (p, False) for p in pairs if p["cached"] == "same"
    ]

    from memee.engine.quality_gate import LARGE_CLUSTER_MERGE_LIMIT, merge_duplicate
    from memee.storage.models import MaturityLevel, MemoryConnection

    failed_in_a_row = 0
    for p, needs_llm in combined:
        a, b, cosine = p["a"], p["b"], p["cosine"]
        if needs_llm:
            verdict_bool = judge_pair(
                _memory_text(a), _memory_text(b),
                base_url=base_url, api_key=api_key, model=model, timeout=timeout,
            )
            if verdict_bool is None:
                # Skip, try again next time; a dead endpoint costs a timeout
                # per question, so a few in a row end the run.
                failed_in_a_row += 1
                if failed_in_a_row >= 3:
                    stats["endpoint_unreachable"] = True
                    break
                continue
            failed_in_a_row = 0
            stats["judged"] += 1
            verdict = "same" if verdict_bool else "different"
            cache_verdict(session, "memory", a.id, b.id, verdict, cosine, commit=commit)
            if verdict == "different":
                stats["different"] += 1
                continue
            stats["same"] += 1

        winner, loser = _pick_winner(a, b)
        entry = {
            "winner_id": winner.id, "winner_title": winner.title,
            "loser_id": loser.id, "loser_title": loser.title,
            "cosine": cosine,
        }
        if apply:
            if int(winner.merge_count or 0) >= LARGE_CLUSTER_MERGE_LIMIT:
                entry["skipped"] = "large_cluster_manual_review"
                stats["pairs"].append(entry)
                continue
            merge_duplicate(
                session, winner, loser.content or "",
                new_tags=list(set(loser.tags or [])), new_title=loser.title,
                similarity=cosine, commit=commit,
            )
            loser.maturity = MaturityLevel.DEPRECATED.value
            loser.deprecated_reason = f"Merged into {winner.id[:8]}"
            session.add(MemoryConnection(
                source_id=loser.id, target_id=winner.id,
                relationship_type="semantic_dup_of", strength=cosine,
            ))
            stats["merged"] += 1
        stats["pairs"].append(entry)

    if commit:
        session.commit()
    else:
        session.flush()
    return stats


# ── Profile-fact grey-band pairs ────────────────────────────────────────────


def find_grey_band_profile_pairs(
    session: Session, *, low: float | None = None, high: float | None = None,
) -> list[dict]:
    """All-pairs grey-band candidates among the active brain's profile facts.

    Profiles are small (tens of facts) so this is an honest all-pairs scan,
    same as ``engine.profile.audit_duplicate_facts``. ``high`` defaults to
    the profile module's own semantic-dedup threshold (0.87) — above it
    ``find_near_duplicate_fact`` / ``audit_duplicate_facts`` already catch
    the pair at write time or in the existing ``memee profile dedupe``.
    """
    from memee.engine.profile import (
        _PROFILE_DEDUP_THRESHOLD_DEFAULT,
        _pair_similarity,
        get_profile,
    )

    low = judge_low_threshold() if low is None else low
    high = _PROFILE_DEDUP_THRESHOLD_DEFAULT if high is None else high

    facts = get_profile(session)
    out: list[dict] = []
    for i in range(len(facts)):
        for j in range(i + 1, len(facts)):
            f1, f2 = facts[i], facts[j]
            if (f1.project or "") != (f2.project or ""):
                continue
            score, method = _pair_similarity(f1.content, f2.content)
            if score is None:
                continue
            if not (low <= score < high):
                continue
            cached = get_cached_verdict(session, "profile", f1.id, f2.id)
            if cached == "different":
                continue
            out.append({"a": f1, "b": f2, "score": score, "method": method, "cached": cached})
    out.sort(key=lambda d: -d["score"])
    return out


def run_profile_dedup_judge(
    session: Session,
    *,
    apply: bool = False,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
    commit: bool = True,
) -> dict:
    """Judge the profile-fact grey band and, with ``apply``, consolidate.

    Mirrors ``engine.profile.dedupe_profile_facts``'s consolidation exactly
    (older/keep, newer/drop, pinned survives, audit-logged) but for pairs the
    LLM — not a fixed threshold — confirmed are the same fact.
    """
    from memee.storage.audit import ACTION_PROFILE_REMOVE, log_event
    from memee.storage.models import utcnow

    stats = {
        "candidates": 0, "judged": 0, "same": 0, "different": 0, "merged": 0,
        "skipped_cached": 0, "endpoint_unreachable": False, "pairs": [],
    }
    pairs = find_grey_band_profile_pairs(session)
    stats["candidates"] = len(pairs)
    if not pairs:
        return stats

    needs_ask = [p for p in pairs if p["cached"] is None]
    stats["skipped_cached"] = len(pairs) - len(needs_ask)

    if needs_ask and not endpoint_reachable(base_url=base_url, model=model):
        stats["endpoint_unreachable"] = True
        needs_ask = []

    combined = [(p, True) for p in needs_ask] + [
        (p, False) for p in pairs if p["cached"] == "same"
    ]

    for p, needs_llm in combined:
        f1, f2, score = p["a"], p["b"], p["score"]
        if needs_llm:
            verdict_bool = judge_pair(
                f"{f1.topic}: {f1.content}", f"{f2.topic}: {f2.content}",
                base_url=base_url, api_key=api_key, model=model, timeout=timeout,
            )
            if verdict_bool is None:
                continue
            stats["judged"] += 1
            verdict = "same" if verdict_bool else "different"
            cache_verdict(session, "profile", f1.id, f2.id, verdict, score, commit=commit)
            if verdict == "different":
                stats["different"] += 1
                continue
            stats["same"] += 1

        older, newer = (
            (f1, f2) if (f1.created_at or utcnow()) <= (f2.created_at or utcnow())
            else (f2, f1)
        )
        entry = {
            "keep_id": older.id, "keep_topic": older.topic,
            "drop_id": newer.id, "drop_topic": newer.topic,
            "score": round(float(score), 4), "method": "llm-judge",
        }
        stats["pairs"].append(entry)
        if apply:
            if newer.pinned and not older.pinned:
                older.pinned = True
            session.delete(newer)
            session.flush()
            log_event(session, ACTION_PROFILE_REMOVE, actor_agent="memee-dedupe-judge")
            stats["merged"] += 1

    if commit:
        session.commit()
    else:
        session.flush()
    return stats


def dream_llm_dedup_enabled() -> bool:
    """``MEMEE_DREAM_LLM=1`` also gates the nightly grey-band judge pass —
    same switch ``engine.decompose`` uses, so one env var opts a whole
    install into every local-LLM-backed nightly pass at once."""
    return os.environ.get("MEMEE_DREAM_LLM", "").strip().lower() in _TRUTHY
