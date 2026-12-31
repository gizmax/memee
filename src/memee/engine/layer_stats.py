"""Shown-vs-used per briefing layer -- the data behind ``memee adoption --layers``.

*Shown* is what ``briefing_bullets`` recorded (every rendered bullet, with its
router layer). Briefing events written before the ledger existed have only
``search_ranking_snapshots`` rows, which hold the task-routed memories and
nothing else; those are folded into ``L1`` so the table is not empty on day
one (counted in ``legacy_briefs``).

*Used* is split in two (2026-11-14), because one of the credit paths is not
evidence of use at all:

* **proven** -- the audit trail holds a ``validate_cited`` (a ``[mem:…]``
  citation, transcript or ``memee cite --confirm``), ``usage_grounded``
  (looked up via ``memory_get`` / ``get_briefing`` and then referred back to),
  ``usage_judged`` (the session-LLM worker judged from the transcript, with a
  verified verbatim quote, that the agent acted on it) or explicit
  ``validate`` row, or a search event accepted it
  (``search_feedback``). ``import:*`` actors are excluded everywhere: a legacy
  ``validate`` row signed by an import is the memory's provenance leaking into
  the actor column, not an agent saying "this worked".
* **credited** -- only a ``validate_implicit`` row: the outcome loop's blanket
  "the briefing showed it and the task went well". Legacy tool-grounded rows
  were logged under this verb too and cannot be told apart, so they read as
  credited -- the conservative direction.

A bullet is counted once: proven if any proven use matches it, otherwise
credited if a credit does. Matching is inside the same conversation when the
briefing carries a session id, otherwise within ``NO_SESSION_WINDOW`` of the
briefing. Context pointers and the staging line have no memory behind them and
are never "used".

Always-on layers (L0 / L0.5 / L0.6 / L0.65) are not credited by the outcome
loop on purpose, so their counts are a floor, not a verdict.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

NO_SESSION_WINDOW = timedelta(hours=6)


def _naive(dt):
    return dt.replace(tzinfo=None) if dt is not None and dt.tzinfo else dt


def _usage_rows(session: Session, cutoff: datetime):
    """``(kind, memory_id, ts, actor_session, actor_agent)`` for every use.

    ``kind`` is ``cited`` / ``grounded`` / ``judged`` / ``explicit`` /
    ``accepted``
    (all proven) or ``credited`` (blanket outcome credit). ``import:*`` actors
    are dropped here, once, so no caller can count them by accident.
    """
    from memee.storage.audit import (
        ACTION_USAGE_GROUNDED,
        ACTION_USAGE_JUDGED,
        ACTION_VALIDATE,
        ACTION_VALIDATE_CITED,
        ACTION_VALIDATE_IMPLICIT,
        is_import_actor,
    )
    from memee.storage.models import AuditEvent, SearchEvent

    kinds = {
        ACTION_VALIDATE_CITED: "cited",
        ACTION_USAGE_GROUNDED: "grounded",
        ACTION_USAGE_JUDGED: "judged",
        ACTION_VALIDATE: "explicit",
        ACTION_VALIDATE_IMPLICIT: "credited",
    }
    for action, mid, ts, sess, agent in session.query(
        AuditEvent.action, AuditEvent.memory_id, AuditEvent.ts,
        AuditEvent.actor_session, AuditEvent.actor_agent,
    ).filter(
        AuditEvent.ts >= cutoff,
        AuditEvent.action.in_(tuple(kinds)),
        AuditEvent.memory_id.isnot(None),
    ):
        if is_import_actor(agent):
            continue
        yield kinds[action], mid, _naive(ts), sess or None, agent
    # A citation also marks the search that had found the note
    # (``telemetry.reconcile_acceptance``): the same use, and until 2026-12-25
    # possibly another app's search. Only a pick nobody cited counts here.
    cited_at = dict(session.query(AuditEvent.memory_id, func.max(AuditEvent.ts)).filter(
        AuditEvent.ts >= cutoff,
        AuditEvent.action.in_((ACTION_VALIDATE_CITED, "self_cited")),
    ).group_by(AuditEvent.memory_id).all())
    for mid, ts, sess, agent in session.query(
        SearchEvent.accepted_memory_id,
        SearchEvent.created_at,
        SearchEvent.session_id,
        SearchEvent.actor_agent,
    ).filter(
        SearchEvent.created_at >= cutoff,
        SearchEvent.accepted_memory_id.isnot(None),
    ):
        if mid in cited_at and _naive(ts) <= _naive(cited_at[mid]):
            continue
        yield "accepted", mid, _naive(ts), sess or None, agent


#: Kinds of use that prove the memory was actually used.
PROVEN_KINDS = ("cited", "grounded", "judged", "explicit", "accepted")


def usage_totals(session: Session, cutoff: datetime) -> dict:
    """Window totals for ``memee adoption`` / ``GET /adoption``.

    ``{"proven": n, "credited": n, "by_kind": {kind: n}, "ignored_import": n}``
    -- counted in audit rows (``accepted`` in search events), not in distinct
    memories. ``ignored_import`` reports how many ``import:*`` usage rows were
    left out, so the exclusion is visible rather than silent.
    """
    from memee.storage.audit import USAGE_CREDIT_ACTIONS, is_import_actor
    from memee.storage.models import AuditEvent

    by_kind = {k: 0 for k in (*PROVEN_KINDS, "credited")}
    for kind, *_rest in _usage_rows(session, cutoff):
        by_kind[kind] += 1
    ignored = sum(
        1 for (agent,) in session.query(AuditEvent.actor_agent).filter(
            AuditEvent.ts >= cutoff,
            AuditEvent.action.in_(USAGE_CREDIT_ACTIONS),
            AuditEvent.memory_id.isnot(None),
        ) if is_import_actor(agent)
    )
    return {
        "proven": sum(by_kind[k] for k in PROVEN_KINDS),
        "credited": by_kind["credited"],
        "by_kind": by_kind,
        "ignored_import": ignored,
    }


def proven_by_agent(session: Session, cutoff: datetime) -> dict[str, int]:
    """Proven uses per acting agent (audit actor / search actor)."""
    out: dict[str, int] = defaultdict(int)
    for kind, _mid, _ts, _sess, agent in _usage_rows(session, cutoff):
        if kind in PROVEN_KINDS:
            out[agent or "unknown"] += 1
    return dict(out)


def layer_usage(session: Session, cutoff: datetime) -> dict:
    """``{"layers": {layer: {...}}, "briefs": n, "legacy_briefs": n}``.

    Each layer carries ``shown``, ``proven``, ``credited`` (disjoint: a bullet
    with proven use is not also counted as credited), ``tokens`` and
    ``distinct``.
    """
    from memee.engine.telemetry import BRIEFING_MARKER, LAYER_ORDER
    from memee.storage.models import (
        BriefingBullet,
        SearchEvent,
        SearchRankingSnapshot,
    )

    events = {
        eid: (_naive(ts), sid)
        for eid, ts, sid in session.query(
            SearchEvent.id, SearchEvent.created_at, SearchEvent.session_id
        ).filter(
            SearchEvent.ranker_version == BRIEFING_MARKER,
            SearchEvent.created_at >= cutoff,
        )
    }
    if not events:
        return {"layers": {}, "briefs": 0, "legacy_briefs": 0}

    shown: list[tuple[str, str, str | None, int]] = []
    with_ledger: set[str] = set()
    for eid, layer, mid, tokens in session.query(
        BriefingBullet.event_id,
        BriefingBullet.layer,
        BriefingBullet.memory_id,
        BriefingBullet.tokens,
    ).join(SearchEvent, SearchEvent.id == BriefingBullet.event_id).filter(
        SearchEvent.ranker_version == BRIEFING_MARKER,
        SearchEvent.created_at >= cutoff,
    ):
        shown.append((eid, layer, mid, int(tokens or 0)))
        with_ledger.add(eid)

    legacy_events = {e for e in events if e not in with_ledger}
    if legacy_events:
        for eid, mid in session.query(
            SearchRankingSnapshot.event_id, SearchRankingSnapshot.memory_id
        ).join(
            SearchEvent, SearchEvent.id == SearchRankingSnapshot.event_id
        ).filter(
            SearchEvent.ranker_version == BRIEFING_MARKER,
            SearchEvent.created_at >= cutoff,
        ):
            if eid in legacy_events:
                shown.append((eid, "L1", mid, 0))

    proven_uses: dict[str, list[tuple[datetime, str | None]]] = defaultdict(list)
    credits: dict[str, list[tuple[datetime, str | None]]] = defaultdict(list)
    for kind, mid, ts, sess, _agent in _usage_rows(session, cutoff):
        bucket = proven_uses if kind in PROVEN_KINDS else credits
        bucket[mid].append((ts, sess))

    def matches(uses, event_id: str, mid: str | None) -> bool:
        if not mid or mid not in uses:
            return False
        ev_ts, ev_sess = events[event_id]
        for ts, sess in uses[mid]:
            if ts < ev_ts:
                continue
            if ev_sess:
                if sess == ev_sess:
                    return True
            elif ts - ev_ts <= NO_SESSION_WINDOW:
                return True
        return False

    layers: dict[str, dict] = {}
    for eid, layer, mid, tokens in shown:
        d = layers.setdefault(
            layer,
            {"shown": 0, "proven": 0, "credited": 0, "tokens": 0,
             "memories": set()},
        )
        d["shown"] += 1
        d["tokens"] += tokens
        if mid:
            d["memories"].add(mid)
        if matches(proven_uses, eid, mid):
            d["proven"] += 1
        elif matches(credits, eid, mid):
            d["credited"] += 1
    for d in layers.values():
        d["distinct"] = len(d.pop("memories"))
    ordered = {k: layers[k] for k in LAYER_ORDER if k in layers}
    for k, v in layers.items():
        ordered.setdefault(k, v)
    return {
        "layers": ordered,
        "briefs": len(events),
        "legacy_briefs": len(legacy_events),
    }
