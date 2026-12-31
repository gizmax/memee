"""REST API v1 — JSON endpoints for dashboard and integrations."""

from __future__ import annotations

from collections import defaultdict

from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session, sessionmaker

from memee.storage.database import get_engine, init_db
from memee.storage.models import (
    AntiPattern,
    Memory,
    MemoryConnection,
    MemoryValidation,
    Project,
    ProjectMemory,
)

router = APIRouter(tags=["api"])


# Engine + sessionmaker are expensive to rebuild (init_db runs DDL + alembic
# stamp on every call). Cache them lazily at module level so every request
# reuses one engine and pulls a new Session from a single factory. The old
# ``get_db()`` ran ``init_db()`` per request — 2.4ms × N requests in hot paths.
_ENGINE = None
_SESSION_FACTORY: sessionmaker | None = None


def _get_factory() -> sessionmaker:
    global _ENGINE, _SESSION_FACTORY
    if _SESSION_FACTORY is None:
        _ENGINE = init_db(get_engine())
        _SESSION_FACTORY = sessionmaker(bind=_ENGINE, autoflush=False)
    return _SESSION_FACTORY


def get_db():
    """FastAPI dependency — yields a Session and guarantees close().

    Must be a generator: FastAPI only runs teardown for generator deps.
    The previous plain-return version leaked a connection per request
    and would eventually exhaust the SQLite pool.
    """
    factory = _get_factory()
    session = factory()
    try:
        yield session
    finally:
        session.close()


def _scope_memories(q):
    """Brain + staging scoping — the same chokepoint every engine read uses:
    only the active brain's circulating (non-staged) rows. The REST reads build
    their own ``session.query(Memory)`` and had been skipping this, leaking
    staged and other-brain rows to any loopback reader."""
    from memee.storage.brains import active_brain
    from memee.storage.staging import active_memories

    return active_brain(active_memories(q))


def _clamp_read_limit(limit: int, *, default: int, maxv: int) -> int:
    """Bound a caller-supplied ``limit`` (negative → unbounded in SQLite)."""
    try:
        n = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, maxv))


@router.get("/stats")
def get_stats(session: Session = Depends(get_db)):
    """Overall org stats."""
    total = session.query(func.count(Memory.id)).scalar() or 0
    if total == 0:
        return {"empty": True}

    maturity = dict(
        session.query(Memory.maturity, func.count(Memory.id))
        .group_by(Memory.maturity).all()
    )
    types = dict(
        session.query(Memory.type, func.count(Memory.id))
        .group_by(Memory.type).all()
    )
    avg_conf = session.query(func.avg(Memory.confidence_score)).scalar() or 0
    projects = session.query(func.count(Project.id)).scalar() or 0
    connections = session.query(func.count(MemoryConnection.source_id)).scalar() or 0

    canon_r = maturity.get("canon", 0) / total
    valid_r = maturity.get("validated", 0) / total
    org_iq = canon_r * 30 + valid_r * 25 + avg_conf * 20 + 0.5 * 15 + 0.97 * 10

    return {
        "total_memories": total,
        "projects": projects,
        "connections": connections,
        "avg_confidence": round(avg_conf, 3),
        "maturity": maturity,
        "types": types,
        "org_iq": round(org_iq, 1),
    }


def _iso(value) -> str | None:
    """ISO-8601 for a datetime column, or ``None``."""
    return value.isoformat() if value else None


def _serialize_memory(m: Memory) -> dict:
    """List-shaped view of a memory for the desktop app + dashboard.

    Carries every field the native client renders. Old keys (``confidence``,
    ``agent``) are kept alongside their canonical twins (``confidence_score``,
    ``source_agent``) so existing consumers of this endpoint don't break.
    """
    return {
        "id": m.id[:8],
        "type": m.type,
        "maturity": m.maturity,
        "title": m.title,
        "confidence": round(m.confidence_score, 3),
        "confidence_score": round(m.confidence_score, 3),
        "validations": m.validation_count,
        "projects": m.project_count,
        "tags": m.tags or [],
        "agent": m.source_agent,
        "source_agent": m.source_agent,
        "realm": m.realm or "professional",
        "sensitivity": m.sensitivity or "internal",
        "updated_at": _iso(m.updated_at) or _iso(m.created_at),
    }


@router.get("/memories")
def list_memories(
    type: str = "",
    maturity: str = "",
    realm: str = "",
    include_personal: bool = False,
    limit: int = 50,
    session: Session = Depends(get_db),
):
    """List memories with optional filters.

    ``realm`` (``professional`` | ``personal`` | ``project``) restricts the
    result to one realm and is honoured verbatim — asking for ``personal``
    returns personal memories. With no ``realm`` the F1 privacy default
    applies: professional + project, personal withheld unless
    ``include_personal=true`` or the brain policy shares it. This is the same
    ``realm_filter.sharing_filters`` chokepoint ``search.py`` uses; owner
    loopback reads see their own confidential rows (no sensitivity ceiling).
    """
    from memee.engine.realm_filter import sharing_filters

    q = _scope_memories(session.query(Memory)).order_by(
        Memory.confidence_score.desc()
    )
    if type:
        q = q.filter(Memory.type == type)
    if maturity:
        q = q.filter(Memory.maturity == maturity)

    realms = [realm] if realm else None
    for _clause in sharing_filters(
        session,
        include_personal=include_personal,
        max_sensitivity=None,
        realms=realms,
    ):
        q = q.filter(_clause)

    memories = q.limit(_clamp_read_limit(limit, default=50, maxv=500)).all()
    return [_serialize_memory(m) for m in memories]


@router.get("/profile")
def get_profile(session: Session = Depends(get_db)):
    """The editable user profile — named facts the user owns (F2).

    Read-only; loopback. Pinned facts sort first, then most-recently updated.
    """
    from memee.engine.profile import describe as describe_fact
    from memee.engine.profile import get_profile as _get_profile

    return [describe_fact(f) for f in _get_profile(session)]


@router.get("/episodes")
def list_episodes(
    project: str = "",
    realm: str = "",
    include_personal: bool = False,
    limit: int = 50,
    session: Session = Depends(get_db),
):
    """Newest-first episodic timeline (F2), realm-filtered and PII-redacted.

    Same "personal is private unless opted in" rule as every other read
    surface: with no ``realm`` the default allow-list is professional +
    project, personal added only with ``include_personal=true`` or a sharing
    policy. ``realm=personal`` is *not* a way around that — it is refused
    (400) unless ``include_personal=true`` comes with it.

    Reads here are shared reads, so what an episode legitimately stores for
    its owner is gated on the way out: bodies are rendered at the ``internal``
    ceiling (email / phone / IBAN → ``[REDACTED]``) and ``secret``-tier rows
    are withheld. ``memee timeline`` on the owner's machine shows the text.
    """
    from fastapi import HTTPException

    from memee.engine.episodes import describe, shared_timeline

    try:
        episodes = shared_timeline(
            session,
            project=project or None,
            realm=realm or None,
            include_personal=include_personal,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    out = []
    for episode in episodes:
        shown = describe(episode, redact=True)
        out.append({
            "id": episode.id[:8],
            "title": shown["title"],
            "summary": shown["summary"],
            "project": episode.project or "",
            "outcome": shown["outcome"],
            "realm": episode.realm,
            "occurred_at": _iso(episode.occurred_at),
        })
    return out


@router.get("/realms/summary")
def realms_summary(session: Session = Depends(get_db)):
    """Per-realm memory counts + edition, for the app's dashboard window.

    Reuses the menubar's ``hub_realm_summary`` so the API and the tray agree
    on the numbers; a NULL realm (legacy row) counts as professional.
    """
    from memee.bar.app import hub_realm_summary

    return hub_realm_summary(session)


@router.get("/anti-patterns")
def list_anti_patterns(session: Session = Depends(get_db)):
    """List all anti-patterns with details."""
    from memee.engine.realm_filter import sharing_filters

    q = _scope_memories(
        session.query(Memory, AntiPattern)
        .join(AntiPattern, AntiPattern.memory_id == Memory.id)
    )
    for _clause in sharing_filters(session):
        q = q.filter(_clause)
    results = q.order_by(Memory.confidence_score.desc()).all()
    return [
        {
            "id": m.id[:8],
            "title": m.title,
            "severity": ap.severity,
            "trigger": ap.trigger,
            "consequence": ap.consequence,
            "alternative": ap.alternative,
            "confidence": round(m.confidence_score, 3),
            "occurrences": ap.occurrences,
            "tags": m.tags or [],
        }
        for m, ap in results
    ]


@router.get("/timeline")
def get_timeline(session: Session = Depends(get_db)):
    """Validation timeline — all validation events over time."""
    validations = (
        session.query(MemoryValidation)
        .order_by(MemoryValidation.created_at)
        .all()
    )
    return [
        {
            "memory_id": v.memory_id[:8],
            "project_id": v.project_id[:8] if v.project_id else None,
            "validated": v.validated,
            "evidence": v.evidence,
            "created_at": v.created_at.isoformat() if v.created_at else None,
        }
        for v in validations
    ]


@router.get("/projects")
def list_projects(session: Session = Depends(get_db)):
    """List projects with memory counts.

    One LEFT OUTER JOIN + GROUP BY replaces the 1 + N pattern that scaled
    linearly with project count (50 projects → 51 queries previously).
    """
    rows = (
        session.query(
            Project.id,
            Project.name,
            Project.stack,
            Project.tags,
            func.count(ProjectMemory.memory_id).label("memories"),
        )
        .outerjoin(ProjectMemory, ProjectMemory.project_id == Project.id)
        .group_by(Project.id)
        .all()
    )
    # A project with zero linked memories has nothing to show — it's a detected
    # or leftover entity, not content — so it's omitted from the list.
    result = [
        {
            "id": r.id[:8],
            "name": r.name,
            "stack": r.stack or [],
            "tags": r.tags or [],
            "memories": int(r.memories or 0),
        }
        for r in rows
        if int(r.memories or 0) > 0
    ]
    return sorted(result, key=lambda x: -x["memories"])


@router.get("/projects/{project_id}/memories")
def list_project_memories(
    project_id: str,
    limit: int = 200,
    session: Session = Depends(get_db),
):
    """Memories linked to one project via ``ProjectMemory``.

    ``project_id`` accepts the full UUID or the 8-char prefix the
    ``/projects`` list hands out. A prefix that matches more than one
    project is treated as "not found" (404) — silently picking one would
    let the app open the wrong project's memories. Ordered by confidence
    so the strongest knowledge shows first, mirroring ``/memories``.
    """
    from fastapi import HTTPException

    matches = (
        session.query(Project.id)
        .filter(Project.id.like(f"{project_id}%"))
        .limit(2)
        .all()
    )
    if not matches:
        raise HTTPException(status_code=404, detail=f"No project matches '{project_id}'.")
    if len(matches) > 1:
        raise HTTPException(
            status_code=404,
            detail=f"'{project_id}' is ambiguous across multiple projects.",
        )
    resolved_id = matches[0].id

    from memee.engine.realm_filter import sharing_filters

    q = _scope_memories(
        session.query(Memory)
        .join(ProjectMemory, ProjectMemory.memory_id == Memory.id)
        .filter(ProjectMemory.project_id == resolved_id)
    )
    for _clause in sharing_filters(session):
        q = q.filter(_clause)
    memories = (
        q.order_by(Memory.confidence_score.desc())
        .limit(_clamp_read_limit(limit, default=200, maxv=500))
        .all()
    )
    return [_serialize_memory(m) for m in memories]


@router.get("/clients")
def list_clients():
    """AI tools/agents Memee is wired into, for the menubar dashboard.

    Reads each tool's config file via ``doctor.detect_ai_tools`` (no writes,
    no network) and returns a compact ``{name, detected, configured}`` row
    per tool. The optional ``connector`` block reports the public-connector
    LaunchAgent/Funnel state (Claude/ChatGPT-over-connector) — best effort,
    never fatal: any probe failure just drops the block.
    """
    from memee.doctor import detect_ai_tools

    clients = [
        {
            "name": t.get("name", t.get("id", "")),
            "detected": bool(t.get("detected")),
            "configured": bool(t.get("configured")),
        }
        for t in detect_ai_tools()
    ]

    result: dict = {"clients": clients}
    try:
        from memee.connector import connector_status

        st = connector_status()
        result["connector"] = {
            "supported": bool(st.get("supported")),
            "installed": bool(st.get("installed")),
            "loaded": bool(st.get("loaded")),
            "funnel": bool(st.get("funnel")),
            "authorized": bool(st.get("authorized")),
            "url": st.get("url") or st.get("public_url") or "",
        }
    except Exception:
        pass

    return result


@router.get("/adoption")
def adoption(since_days: int = 30, session: Session = Depends(get_db)):
    """Per-agent adoption for the app dashboard: is each agent actually USING
    the memory? Briefings + searches (reads), how many searches were used
    (acceptance), and records — attributed to the agent that issued them."""
    from datetime import timedelta

    from sqlalchemy import func

    from memee.engine.telemetry import BRIEFING_MARKER
    from memee.storage.models import AuditEvent, SearchEvent, utcnow

    days = max(1, min(int(since_days or 30), 365))
    cutoff = utcnow() - timedelta(days=days)

    per: dict[str, dict] = {}

    def _row(agent):
        return per.setdefault(
            agent or "unknown",
            {"agent": agent or "unknown", "briefs": 0, "searches": 0,
             "used": 0, "records": 0},
        )

    for agent, ranker, accepted_id in session.query(
        SearchEvent.actor_agent, SearchEvent.ranker_version,
        SearchEvent.accepted_memory_id,
    ).filter(SearchEvent.created_at >= cutoff).all():
        r = _row(agent)
        if ranker == BRIEFING_MARKER:
            r["briefs"] += 1
        else:
            r["searches"] += 1
            if accepted_id:
                r["used"] += 1

    for agent, cnt in session.query(
        AuditEvent.actor_agent, func.count(AuditEvent.id)
    ).filter(AuditEvent.ts >= cutoff, AuditEvent.action == "record").group_by(
        AuditEvent.actor_agent).all():
        _row(agent)["records"] += int(cnt or 0)

    # Proven use vs blanket credit (engine/layer_stats): ``proven`` per agent
    # is evidence of use (citation, grounded lookup, explicit validate,
    # accepted search); ``credited`` is the outcome loop's blanket credit and
    # is reported only as a total — it proves nothing about use. Acceptance
    # stays accepted / searches, i.e. proven-only. ``import:*`` actors are
    # excluded from both.
    from memee.engine.layer_stats import proven_by_agent, usage_totals

    proven = proven_by_agent(session, cutoff)
    for agent in proven:
        _row(agent)

    rows = []
    for r in per.values():
        r["acceptance"] = round(r["used"] / r["searches"], 3) if r["searches"] else None
        r["reads"] = r["briefs"] + r["searches"]
        r["proven"] = int(proven.get(r["agent"], 0))
        rows.append(r)
    rows.sort(key=lambda x: (x["reads"] + x["records"]), reverse=True)
    totals = usage_totals(session, cutoff)
    return {
        "since_days": days,
        "agents": rows,
        "usage": {
            "proven": totals["proven"],
            "credited": totals["credited"],
            "by_kind": totals["by_kind"],
            "ignored_import": totals["ignored_import"],
        },
    }


@router.get("/agents")
def list_agents(session: Session = Depends(get_db)):
    """Agent effectiveness stats.

    Two grouped queries replace 1 + 2*N: the old code ran an avg + a
    type-count query per agent (1001 queries at 500 agents). Now:
      Q1: per-agent (count, avg_confidence)
      Q2: per-(agent, type) count → pivoted in Python
    """
    base_rows = (
        session.query(
            Memory.source_agent,
            func.count(Memory.id).label("memories"),
            func.avg(Memory.confidence_score).label("avg_conf"),
        )
        .filter(Memory.source_agent.isnot(None))
        .group_by(Memory.source_agent)
        .all()
    )

    type_rows = (
        session.query(
            Memory.source_agent,
            Memory.type,
            func.count(Memory.id).label("count"),
        )
        .filter(Memory.source_agent.isnot(None))
        .group_by(Memory.source_agent, Memory.type)
        .all()
    )

    types_by_agent: dict[str, dict[str, int]] = defaultdict(dict)
    for agent_name, mtype, mcount in type_rows:
        types_by_agent[agent_name][mtype] = int(mcount or 0)

    result = []
    for agent_name, mem_count, avg_conf in base_rows:
        tcounts = types_by_agent.get(agent_name, {})
        result.append({
            "name": agent_name,
            "memories": int(mem_count or 0),
            "avg_confidence": round(float(avg_conf or 0.0), 3),
            "patterns": tcounts.get("pattern", 0),
            "anti_patterns": tcounts.get("anti_pattern", 0),
            "decisions": tcounts.get("decision", 0),
            "lessons": tcounts.get("lesson", 0),
        })

    return sorted(result, key=lambda x: -x["avg_confidence"])


@router.get("/confidence-distribution")
def confidence_distribution(session: Session = Depends(get_db)):
    """Confidence score distribution in buckets."""
    memories = session.query(Memory.confidence_score).all()
    buckets = defaultdict(int)
    for (conf,) in memories:
        bucket = round(conf * 10) / 10
        buckets[f"{bucket:.1f}"] += 1
    return dict(sorted(buckets.items()))


@router.get("/retrieval")
def get_retrieval_metrics(session: Session = Depends(get_db)):
    """Retrieval health: hit@1, hit@3, acceptance rate, p50 latency.

    Rolled up over 1 / 7 / 30 day trailing windows. Also returns a 30-day
    daily sparkline of hit@1 so the dashboard can render a small trend line
    without a separate request.

    Notes on honesty:
      * ``hit_at_1``: share of events where ``accepted_memory_id == top_memory_id``.
      * ``hit_at_3``: events where the caller recorded ``position_of_accepted < 3``.
        Acceptances without a known position do NOT count toward hit@3.
      * ``time_to_solution_p50_ms`` is a **proxy** — we use search latency for
        events that ended in an acceptance. Until Memee emits a real "solved"
        event from the agent, this understates true time-to-solution.
    """
    from memee.engine.telemetry import compute_retrieval_metrics, hit_at_1_sparkline

    windows = {
        "day_1": compute_retrieval_metrics(session, window_days=1),
        "day_7": compute_retrieval_metrics(session, window_days=7),
        "day_30": compute_retrieval_metrics(session, window_days=30),
    }
    return {
        "windows": windows,
        "hit_at_1_sparkline_30d": hit_at_1_sparkline(session, days=30),
        "notes": {
            "time_to_solution_p50_ms": (
                "Proxy: search latency for events that ended in acceptance. "
                "No separate 'solved' event is emitted yet."
            ),
            "hit_at_3": (
                "Counts acceptances with a known 0-based position < 3. "
                "Acceptances without position are excluded."
            ),
        },
    }


@router.get("/impact")
def get_impact(session: Session = Depends(get_db)):
    """Honest impact counters: warnings shown / acknowledged / avoided.

    Mirrors ``memee.engine.impact.get_impact_summary``. The ``mistakes_avoided``
    figure only counts project_memories rows with ``outcome = 'avoided'`` AND
    ``outcome_evidence_type`` set (diff, test_failure, review_comment, pr_url,
    or agent_feedback) — no evidence, no avoidance.
    """
    from memee.engine.impact import get_impact_summary

    return get_impact_summary(session)
