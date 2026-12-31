"""Retrieval telemetry — record a SearchEvent per search_memories call.

Design notes
------------
* Called **best-effort** from ``search_memories``. Any exception (missing
  table on an un-migrated DB, locked DB during a write storm, serialization
  error, etc.) must NOT touch the caller's session in any way. The error
  path used to call ``session.rollback()`` on the caller — that nuked
  pending writes on the callsite (FastAPI handler, CLI) and silently lost
  data. Everything here now happens on a fresh session derived from the
  caller's engine bind, and all exceptions are swallowed locally.
* Gated by the ``MEMEE_TELEMETRY`` env var (default ON). Set to ``0``,
  ``off``, or ``false`` to disable — useful for perf benchmarks and for
  embedded agents that really cannot afford a write per search.
* The acceptance side is a separate helper (``mark_event_accepted``) that
  the MCP tool ``search_feedback`` and the CLI ``memee feedback`` both
  call. It is intentionally split from recording because we rarely know at
  search-time which (if any) result the agent will actually use.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Iterable

from sqlalchemy.orm import Session

from memee.storage.models import SearchEvent

logger = logging.getLogger(__name__)

# A briefing is a READ of the memory (agent consulted it at task start), but not
# a ranked search with an acceptance — so it rides in ``search_events`` with this
# sentinel ``ranker_version`` and is EXCLUDED from hit@k, while still counting
# toward per-agent adoption.
BRIEFING_MARKER = "briefing"


class _IdOnly:
    """Minimal stand-in for a ``Memory`` row.

    ``_persist_ranking_snapshot`` only reads ``id`` plus optional feature
    attributes, so a briefing (which knows ids, not ranking features) can
    reuse the same writer without loading rows it does not need.
    """

    __slots__ = ("id",)

    def __init__(self, memory_id: str) -> None:
        self.id = memory_id


def _telemetry_enabled() -> bool:
    """Default ON. Explicit MEMEE_TELEMETRY=0/off/false disables."""
    v = os.environ.get("MEMEE_TELEMETRY", "1").strip().lower()
    return v not in ("0", "off", "false", "no")


def _resolve_bind(session: Session):
    """Best-effort bind resolver. Returns None if the caller's session cannot
    produce one (mocks, torn-down engines, etc.) — we simply skip the write
    rather than fall back to anything that could touch the caller session.
    """
    try:
        return session.get_bind()
    except Exception as e:
        logger.debug("telemetry: caller has no bind, skipping: %s", e)
        return None


def record_search_event(
    session: Session,
    query_text: str,
    results: Iterable,
    latency_ms: float,
    ranker_version: str = "rrf_v1",
    ranker_model_id: str | None = None,
    snapshot_features: bool = True,
) -> str | None:
    """Persist a SearchEvent for this search.

    Parameters
    ----------
    results:
        The list-of-dicts returned by ``search_memories``. We only need the
        top row's memory id and the count — we don't store the full payload.
    latency_ms:
        Wall time for the whole search, measured by the caller (search.py).

    Returns the new event id, or ``None`` if telemetry was skipped or errored.
    Callers MUST tolerate a ``None`` return. **This function never touches the
    caller session** — the telemetry write happens on a fresh session bound
    to the same engine, and every failure path returns ``None`` silently.
    """
    if not _telemetry_enabled():
        return None

    bind = _resolve_bind(session)
    if bind is None:
        return None

    try:
        results_list = list(results) if not isinstance(results, list) else results
        top_memory_id = None
        if results_list:
            top = results_list[0]
            mem = top.get("memory") if isinstance(top, dict) else None
            if mem is not None:
                top_memory_id = getattr(mem, "id", None)

        try:
            from memee.provenance import resolve_actor

            actor_agent, actor_session = resolve_actor()
            actor_session = (actor_session or "")[:255] or None
        except Exception:
            actor_agent = actor_session = None

        event = SearchEvent(
            query_text=(query_text or "")[:2000],
            returned_count=len(results_list),
            top_memory_id=top_memory_id,
            latency_ms=float(latency_ms) if latency_ms is not None else 0.0,
            ranker_version=ranker_version,
            ranker_model_id=ranker_model_id,
            actor_agent=actor_agent,
            session_id=actor_session,
        )
    except Exception as e:  # pragma: no cover
        logger.debug("telemetry: event construction failed: %s", e)
        return None

    # Use a fresh short-lived session bound to the same engine. This
    # decouples telemetry durability from the caller's transaction: when
    # a FastAPI handler rolls back (or a CLI Ctrl-C), the telemetry row is
    # already committed on its own connection and will not be wiped.
    from sqlalchemy.orm import Session as SASession

    tele_session = None
    try:
        tele_session = SASession(bind=bind, autoflush=False)
        tele_session.add(event)
        tele_session.flush()
        event_id = event.id
        # R9 hard-negative mining (#4): persist per-candidate features for
        # the top-N rows so the offline trainer can mine pairs even after
        # the underlying memories are edited or deleted.
        if snapshot_features:
            _persist_ranking_snapshot(tele_session, event_id, results_list)
        tele_session.commit()
        return event_id
    except Exception as e:  # pragma: no cover — never raise into the caller
        logger.debug("telemetry: record_search_event failed: %s", e)
        if tele_session is not None:
            try:
                tele_session.rollback()
            except Exception:
                pass
        return None
    finally:
        if tele_session is not None:
            try:
                tele_session.close()
            except Exception:
                pass


# Cap the per-event snapshot size so a runaway limit=200 search doesn't write
# 200 ranking rows per query. 25 covers the top-3 acceptance window with
# breathing room for hard-negative mining without bloating the table.
SNAPSHOT_TOP_N = 25


def _persist_ranking_snapshot(session, event_id: str, results: list) -> None:
    """Write top-N ranking-feature rows for one SearchEvent.

    R10 perf: switched from ``session.add()`` per row to a single
    ``bulk_insert_mappings`` call. The ORM identity-map / event hooks add
    ~3 ms of overhead on a 25-row insert; bulk insert is ~1.5 ms with the
    same on-disk shape. Net ≈ 6.88 ms → 4.17 ms per event in the
    speed-sweep microbench.
    """
    if not results:
        return
    from memee.storage.models import SearchRankingSnapshot
    import uuid

    rows: list[dict] = []
    for rank, item in enumerate(results[:SNAPSHOT_TOP_N]):
        if not isinstance(item, dict):
            continue
        memory = item.get("memory")
        if memory is None:
            continue
        feats = item.get("features") or {}
        memory_id = getattr(memory, "id", None)
        if memory_id is None:
            continue
        rows.append({
            "id": str(uuid.uuid4()),
            "event_id": event_id,
            "memory_id": memory_id,
            "rank": rank,
            "bm25_score": float(item.get("bm25_score") or 0.0),
            "bm25_rank": feats.get("bm25_rank"),
            "vector_score": float(item.get("vector_score") or 0.0),
            "vector_rank": feats.get("vector_rank"),
            "rrf_score": float(feats.get("rrf_score") or 0.0),
            "tag_score": float(item.get("tag_score") or 0.0),
            "confidence_boost": float(item.get("confidence_boost") or 0.0),
            "title_phrase_match": bool(feats.get("title_phrase_match", False)),
            "intent_multiplier": float(feats.get("intent_multiplier") or 1.0),
            "memory_confidence": getattr(memory, "confidence_score", None),
            "memory_maturity": getattr(memory, "maturity", None),
            "memory_type": getattr(memory, "type", None),
            "memory_validation_count": getattr(memory, "validation_count", None),
        })
    if rows:
        session.bulk_insert_mappings(SearchRankingSnapshot, rows)


# Briefing bullet glyphs (engine/router._bullet). Only the **task-routed**
# layer is evidence that a memory helped: Layer 0 criticals (``•``) and
# Layer 0.5 pinned policies (``→``) are shown on every briefing regardless of
# the task, and Layer 0.7 re-check candidates (``?``) are shown *because they
# are doubted*. Crediting any of those for a successful task would be
# rewarding a memory for existing.
_ROUTED_GLYPH = "✓"
# ``[CRITICAL]`` / ``[HIGH]`` / … — the routed-warnings glyph. Critical is
# excluded: it is the same always-on population as Layer 0.
# Letters only: ``[!]`` is not a severity, and accepting it widened the
# forgery surface a memory title could aim at (audit LOW-3).
_SEVERITY_GLYPH_RE = re.compile(r"^\[([A-Z]{1,12})\]$")
_ALWAYS_SHOWN_SEVERITIES = frozenset({"CRITICAL"})

_BULLET_RE = re.compile(
    r"^\s*(?P<glyph>✓|•|→|\?|\[[A-Z]{1,12}\])\s+\[mem:(?P<hash>[0-9a-fA-F]{4,32})\b"
)

# One briefing shows a handful of bullets; anything past this is a malformed
# input and not worth a database round-trip.
MAX_BRIEFING_REFS = 25


def routed_hashes(briefing_text: str) -> list[str]:
    """Short hashes of the **task-routed** memories a briefing rendered.

    Parses the rendered briefing rather than instrumenting the router: the
    text is what the agent actually saw (after the compact trim drops
    bullets that did not fit), and it carries the layer glyph on every
    line. Returns hashes in render order, de-duplicated, never raising.
    """
    out: list[str] = []
    seen: set[str] = set()
    for line in (briefing_text or "").splitlines():
        m = _BULLET_RE.match(line)
        if not m:
            continue
        glyph = m.group("glyph")
        if glyph != _ROUTED_GLYPH:
            sev = _SEVERITY_GLYPH_RE.match(glyph)
            if sev is None or sev.group(1) in _ALWAYS_SHOWN_SEVERITIES:
                continue
        h = m.group("hash").lower()
        if h in seen:
            continue
        seen.add(h)
        out.append(h)
        if len(out) >= MAX_BRIEFING_REFS:
            break
    return out


def _resolve_short_hashes(s, hashes: list[str]) -> list[str]:
    """Short hashes → memory ids, in the order given. Ambiguous prefixes drop.

    One query for the whole briefing (the hook path runs on every prompt).
    """
    if not hashes:
        return []
    from sqlalchemy import or_

    from memee.engine.citations import short_hash
    from memee.storage.models import Memory

    rows = (
        s.query(Memory.id)
        .filter(or_(*[Memory.id.like(f"{h}%") for h in hashes]))
        .limit(len(hashes) * 4 + 8)
        .all()
    )
    by_hash: dict[str, list[str]] = {}
    for (mid,) in rows:
        by_hash.setdefault(short_hash(mid).lower(), []).append(mid)
    out: list[str] = []
    for h in hashes:
        candidates = by_hash.get(h) or []
        if len(candidates) == 1:          # ambiguous prefix → skip, never guess
            out.append(candidates[0])
    return out


# Layer tag per rendered line glyph (engine/router.py). The briefing is read
# back from its text — what the agent actually saw, after every trim — so the
# ledger cannot drift from what was injected.
_LAYER_BY_GLYPH = {
    "•": "L0",      # critical anti-patterns
    "→": "L0.5",    # pinned / authoritative
    "○": "L0.6",    # open-context pointers ([ctx:…])
    "◇": "L0.65",   # staging backlog line
    "?": "L0.7",    # canon re-check
    "⚠": "L0.8",    # conscience (known failures)
    "✓": "L1",      # task-routed knowledge
}
#: Layer 1 warnings render as ``[SEVERITY]``; they are routed, not always-on.
LAYER_WARNING = "L1w"
#: Display order for ``memee adoption --layers``.
LAYER_ORDER = ("L0", "L0.5", "L0.6", "L0.65", "L0.7", "L0.8", "L1", "L1w")
#: Layers the router shows regardless of the task (never a signal of use).
ALWAYS_ON_LAYERS = frozenset({"L0", "L0.5", "L0.6", "L0.65"})

_LAYER_LINE_RE = re.compile(
    r"^\s*(?P<glyph>[•→○◇?⚠✓]|\[[A-Z]{1,12}\])\s+(?P<rest>.*)$"
)
_REF_RE = re.compile(r"\[(?P<kind>mem|ctx):(?P<hash>[0-9a-fA-F]{4,32})\b")


def parse_briefing_bullets(briefing_text: str) -> list[dict]:
    """Every bullet a rendered briefing contains, tagged with its layer.

    Returns ``[{"layer", "kind", "ref", "tokens", "rank"}]`` in render order;
    ``kind`` is ``mem`` / ``ctx`` / ``""`` (the staging line has no handle),
    ``ref`` the lower-cased short hash. Section headers, the footer and the
    token line are not bullets. Never raises.
    """
    out: list[dict] = []
    for line in (briefing_text or "").splitlines():
        m = _LAYER_LINE_RE.match(line)
        if not m:
            continue
        glyph = m.group("glyph")
        layer = _LAYER_BY_GLYPH.get(glyph)
        if layer is None:
            if not _SEVERITY_GLYPH_RE.match(glyph):
                continue
            layer = LAYER_WARNING
        ref = _REF_RE.search(m.group("rest"))
        out.append({
            "layer": layer,
            "kind": ref.group("kind") if ref else "",
            "ref": ref.group("hash").lower() if ref else "",
            "tokens": max(1, len(line.strip()) // 4),
            "rank": len(out),
            "rest": m.group("rest"),
        })
        if len(out) >= 4 * MAX_BRIEFING_REFS:
            break
    return out


def _persist_briefing_bullets(s, event_id: str, briefing_text: str) -> int:
    """Write the layer ledger for one briefing event. Returns rows written."""
    import uuid

    from memee.storage.models import BriefingBullet

    bullets = parse_briefing_bullets(briefing_text)
    if not bullets:
        return 0
    hashes = sorted({b["ref"] for b in bullets if b["kind"] == "mem"})
    id_by_hash: dict[str, str] = {}
    if hashes:
        ids = _resolve_short_hashes(s, hashes)
        # _resolve_short_hashes drops unresolved/ambiguous prefixes, so map
        # back by prefix instead of by position.
        for mid in ids:
            for h in hashes:
                if mid.lower().startswith(h):
                    id_by_hash[h] = mid
    from memee.engine.brief_trim import _DIGEST_LAYERS, line_digest

    rows = [
        {
            "id": str(uuid.uuid4()),
            "event_id": event_id,
            "memory_id": id_by_hash.get(b["ref"]) if b["kind"] == "mem" else None,
            # A handle-less always-on line (the staging backlog) stores a
            # digest of its text, so the once-per-session rule
            # (brief_trim.drop_once_per_session) can tell "changed" apart.
            "ref": b["ref"] or (
                line_digest(b["rest"]) if b["layer"] in _DIGEST_LAYERS else None
            ),
            "layer": b["layer"],
            "rank": b["rank"],
            "tokens": b["tokens"],
        }
        for b in bullets
    ]
    from memee.storage.models import utcnow

    now = utcnow()
    for r in rows:
        r["created_at"] = now
    s.bulk_insert_mappings(BriefingBullet, rows)
    return len(rows)


def record_briefing_event(
    session: Session, task: str, memory_count: int,
    top_memory_id: str | None = None,
    *,
    briefing_text: str | None = None,
    shown_memory_ids: Iterable[str] | None = None,
    session_id: str | None = None,
    agent: str | None = None,
) -> str | None:
    """Record that an agent consulted a briefing (a READ of the memory).

    Same best-effort, env-gated, own-session contract as
    :func:`record_search_event`. Tagged with ``ranker_version=BRIEFING_MARKER``
    so it counts toward per-agent adoption but never toward hit@k. Returns the
    event id or None.

    ``briefing_text`` (or an explicit ``shown_memory_ids``) additionally
    persists *which* task-routed memories the briefing showed, as
    ``SearchRankingSnapshot`` rows — the input implicit outcome learning
    reads at Stop time (``engine/outcome.learn_from_outcome``). Only routed
    bullets are recorded; see :func:`routed_hashes`.

    ``session_id`` defaults to ``provenance.current_session()`` so the Stop
    hook of the same conversation can find its own briefings.
    """
    if not _telemetry_enabled():
        return None
    bind = _resolve_bind(session)
    if bind is None:
        return None
    try:
        from memee.provenance import resolve_actor

        resolved_agent, resolved_session = resolve_actor()
        agent = (agent or "").strip()[:255] or resolved_agent
        sess_id = (session_id or resolved_session or "").strip()[:255] or None
    except Exception:
        agent = (agent or "").strip()[:255] or None
        sess_id = (session_id or "").strip()[:255] or None

    from sqlalchemy.orm import Session as SASession

    s = None
    try:
        s = SASession(bind=bind, autoflush=False)
        ev = SearchEvent(
            query_text=(task or "")[:2000],
            returned_count=int(memory_count or 0),
            top_memory_id=top_memory_id,
            latency_ms=0.0,
            ranker_version=BRIEFING_MARKER,
            actor_agent=agent,
            session_id=sess_id,
        )
        s.add(ev)
        s.flush()
        try:
            ids = list(shown_memory_ids or [])
            if not ids and briefing_text:
                ids = _resolve_short_hashes(s, routed_hashes(briefing_text))
            if ids:
                _persist_ranking_snapshot(
                    s, ev.id, [{"memory": _IdOnly(mid)} for mid in ids]
                )
        except Exception as e:  # pragma: no cover — the event still stands
            logger.debug("telemetry: briefing snapshot failed: %s", e)
        try:
            if briefing_text:
                _persist_briefing_bullets(s, ev.id, briefing_text)
        except Exception as e:  # pragma: no cover — the event still stands
            logger.debug("telemetry: briefing bullets failed: %s", e)
        s.commit()
        return ev.id
    except Exception as e:  # pragma: no cover — telemetry never breaks a read
        logger.debug("telemetry: record_briefing_event failed: %s", e)
        if s is not None:
            try:
                s.rollback()
            except Exception:
                pass
        return None
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


def mark_event_accepted(
    session: Session,
    event_id: str,
    memory_id: str,
    position: int | None = None,
) -> bool:
    """Record that the caller used ``memory_id`` from the search.

    ``position`` is the 0-based rank inside the returned list. If the caller
    doesn't know (common for MCP tools that lost the ordering), leave it
    None — we can still count the acceptance, just not the hit@3 bucket.

    As with ``record_search_event``, the write is done on a fresh session
    bound to the same engine so that a telemetry failure cannot roll back
    the caller's unrelated pending work.

    Returns True on success, False if the event is missing or the write
    failed. Callers may ignore the return.
    """
    bind = _resolve_bind(session)
    if bind is None:
        return False

    from sqlalchemy.orm import Session as SASession

    tele_session = None
    try:
        tele_session = SASession(bind=bind, autoflush=False)
        ev = tele_session.get(SearchEvent, event_id)
        if ev is None:
            return False
        # Confidence learning fires only on the event's FIRST acceptance. A
        # later change of pick still updates accepted_memory_id (so hit@k stays
        # accurate) but must not teach again — otherwise re-marking the same
        # pick, or toggling A→B→A, would inflate confidence per click.
        first_accept = ev.accepted_memory_id is None
        ev.accepted_memory_id = memory_id
        if position is not None:
            ev.position_of_accepted = int(position)
        tele_session.commit()
        if first_accept:
            _learn_from_acceptance(bind, memory_id)
        return True
    except Exception as e:  # pragma: no cover
        logger.debug("telemetry: mark_event_accepted failed: %s", e)
        if tele_session is not None:
            try:
                tele_session.rollback()
            except Exception:
                pass
        return False
    finally:
        if tele_session is not None:
            try:
                tele_session.close()
            except Exception:
                pass


def _usage_learning_enabled() -> bool:
    """Whether real usage feeds back into confidence. On by default; off with
    ``MEMEE_USAGE_LEARNING=0``."""
    import os

    return os.environ.get("MEMEE_USAGE_LEARNING", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _learn_from_acceptance(bind, memory_id: str) -> None:
    """A memory the agent actually USED is weak positive evidence — soft-validate
    it so confidence rises with real use, not just with recording. Best-effort
    on its own session; a failure here never affects the caller or telemetry."""
    if not _usage_learning_enabled():
        return
    from sqlalchemy.orm import Session as SASession

    s = None
    try:
        from memee.engine.confidence import soft_validate
        from memee.storage.models import Memory

        s = SASession(bind=bind, autoflush=False)
        mem = s.get(Memory, memory_id)
        if mem is not None:
            soft_validate(mem)
            s.commit()
    except Exception as e:  # pragma: no cover — learning must never break a read
        logger.debug("telemetry: acceptance learning failed: %s", e)
        if s is not None:
            try:
                s.rollback()
            except Exception:
                pass
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


def reconcile_acceptance(
    session: Session,
    memory_id: str,
    *,
    max_lookback_events: int = 50,
    session_id: str = "",
) -> str | None:
    """Link an explicit memory use back to the search that surfaced it.

    When the agent confirms it applied ``memory_id`` (e.g. via
    ``memee cite --confirm``), credit the most recent SearchEvent that
    actually surfaced that memory and hasn't already recorded an
    acceptance. This is what fills ``accepted_memory_id`` — the signal
    behind hit@1 / hit@3 / acceptance-rate — which otherwise stays 0%
    because the agent never sees a raw ``event_id`` to feed back through
    ``mark_event_accepted`` / ``search_feedback``.

    Only the most recent ``max_lookback_events`` unaccepted events are
    scanned, newest first, so a confirm can't retroactively credit an
    ancient, unrelated search. An event "surfaced" the memory if it was
    the top hit (``top_memory_id``) or appeared in the event's ranking
    snapshot. ``position_of_accepted`` is set from the snapshot rank (0
    for a top hit) so hit@k buckets stay honest. With ``session_id`` a search
    another conversation made is never credited.

    Returns the event id it marked, or ``None`` if nothing matched. Like
    the rest of telemetry, never raises into the caller and never touches
    the caller's transaction (uses a fresh session on the same bind).
    """
    bind = _resolve_bind(session)
    if bind is None:
        return None

    from sqlalchemy.orm import Session as SASession

    from memee.storage.models import SearchRankingSnapshot

    tele_session = None
    try:
        tele_session = SASession(bind=bind, autoflush=False)
        recent = (
            tele_session.query(SearchEvent)
            .filter(
                SearchEvent.accepted_memory_id.is_(None),
                # A briefing is not a ranked search: it is excluded from
                # hit@k, from LTR training and from the pass-over decay, so
                # crediting one would *lose* the acceptance rather than
                # record it. Since v2.7 briefings also carry a ranking
                # snapshot (implicit outcome learning), which is exactly what
                # would have made them match here.
                (SearchEvent.ranker_version != BRIEFING_MARKER)
                | (SearchEvent.ranker_version.is_(None)),
                *([(SearchEvent.session_id == session_id)
                   | SearchEvent.session_id.is_(None)] if session_id else []),
            )
            .order_by(SearchEvent.created_at.desc())
            .limit(max_lookback_events)
            .all()
        )
        if not recent:
            return None

        recent_ids = [e.id for e in recent]
        snap_rows = (
            tele_session.query(
                SearchRankingSnapshot.event_id, SearchRankingSnapshot.rank
            )
            .filter(
                SearchRankingSnapshot.event_id.in_(recent_ids),
                SearchRankingSnapshot.memory_id == memory_id,
            )
            .all()
        )
        rank_by_event = {ev_id: rank for ev_id, rank in snap_rows}

        # Walk newest → oldest; the first event that surfaced the memory
        # wins (the search most likely responsible for the application).
        for ev in recent:
            if ev.top_memory_id == memory_id:
                position = 0
            elif ev.id in rank_by_event:
                position = rank_by_event[ev.id]
            else:
                continue
            ev.accepted_memory_id = memory_id
            ev.position_of_accepted = int(position)
            tele_session.commit()
            return ev.id
        return None
    except Exception as e:  # pragma: no cover — never raise into the caller
        logger.debug("telemetry: reconcile_acceptance failed: %s", e)
        if tele_session is not None:
            try:
                tele_session.rollback()
            except Exception:
                pass
        return None
    finally:
        if tele_session is not None:
            try:
                tele_session.close()
            except Exception:
                pass


def compute_retrieval_metrics(session: Session, window_days: int) -> dict:
    """Compute hit@1 / hit@3 / accepted_rate / p50 latency over a window.

    Window: events with ``created_at >= now - window_days``.
    All ratios are reported as floats in [0, 1]; latency is milliseconds.
    When there are zero events, all metrics are 0 and ``total`` is 0 — we do
    NOT raise or return None, so dashboard consumers can render a flat panel.
    """
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import and_

    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)

    # Briefings are reads, not ranked searches — keep them out of hit@k.
    base_q = session.query(SearchEvent).filter(
        SearchEvent.created_at >= cutoff,
        (SearchEvent.ranker_version != BRIEFING_MARKER)
        | (SearchEvent.ranker_version.is_(None)),
    )
    total = base_q.count()
    if total == 0:
        return {
            "window_days": window_days,
            "total": 0,
            "accepted": 0,
            "hit_at_1": 0.0,
            "hit_at_3": 0.0,
            "accepted_memory_rate": 0.0,
            "time_to_solution_p50_ms": 0.0,
        }

    accepted_q = base_q.filter(SearchEvent.accepted_memory_id.isnot(None))
    accepted = accepted_q.count()

    # hit@1: accepted == top. Counted on ALL events (share of events where
    # the caller both accepted AND their pick equals the top result).
    hit_at_1_count = (
        base_q.filter(
            and_(
                SearchEvent.accepted_memory_id.isnot(None),
                SearchEvent.top_memory_id.isnot(None),
                SearchEvent.accepted_memory_id == SearchEvent.top_memory_id,
            )
        ).count()
    )

    # hit@3: acceptance with known position < 3, OR the accepted pick equals the
    # top result (that IS position 0, even when the caller gave no explicit
    # rank). Without the second clause a positionless top-acceptance counted
    # toward hit@1 but not hit@3, so hit@1 could exceed hit@3 — an impossible
    # ordering, since hit@k is non-decreasing in k.
    from sqlalchemy import or_

    hit_at_3_count = (
        base_q.filter(
            SearchEvent.accepted_memory_id.isnot(None),
            or_(
                and_(
                    SearchEvent.position_of_accepted.isnot(None),
                    SearchEvent.position_of_accepted < 3,
                ),
                and_(
                    SearchEvent.top_memory_id.isnot(None),
                    SearchEvent.accepted_memory_id == SearchEvent.top_memory_id,
                ),
            ),
        ).count()
    )

    # p50 latency among accepted events (proxy for time-to-solution, since we
    # don't yet emit a "solved" event). Reported as a proxy in the API.
    latencies = [
        row[0]
        for row in accepted_q.with_entities(SearchEvent.latency_ms).all()
        if row[0] is not None
    ]
    p50 = _p50(latencies)

    return {
        "window_days": window_days,
        "total": total,
        "accepted": accepted,
        "hit_at_1": round(hit_at_1_count / total, 4),
        "hit_at_3": round(hit_at_3_count / total, 4),
        "accepted_memory_rate": round(accepted / total, 4),
        "time_to_solution_p50_ms": round(p50, 2),
    }


def _p50(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return float(s[mid])
    return (s[mid - 1] + s[mid]) / 2.0


def hit_at_1_sparkline(session: Session, days: int = 30) -> list[dict]:
    """One entry per calendar day: {date, hit_at_1, total}. Newest last.

    Used by the dashboard 30-day sparkline. Days with zero events report
    hit_at_1 = 0 so the chart has a complete time axis.
    """
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    out: list[dict] = []
    for i in range(days - 1, -1, -1):
        day = today - timedelta(days=i)
        start = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
        end = start + timedelta(days=1)
        day_q = session.query(SearchEvent).filter(
            SearchEvent.created_at >= start, SearchEvent.created_at < end
        )
        total = day_q.count()
        if total == 0:
            out.append({"date": day.isoformat(), "hit_at_1": 0.0, "total": 0})
            continue
        from sqlalchemy import and_

        hit1 = day_q.filter(
            and_(
                SearchEvent.accepted_memory_id.isnot(None),
                SearchEvent.top_memory_id.isnot(None),
                SearchEvent.accepted_memory_id == SearchEvent.top_memory_id,
            )
        ).count()
        out.append({
            "date": day.isoformat(),
            "hit_at_1": round(hit1 / total, 4),
            "total": total,
        })
    return out
