"""Consolidation: a cluster of variants becomes one rule.

The pairwise dedup judge (:mod:`memee.engine.dedup_judge`) merges two
memories only when they state the *same* claim. A brain that learns from
sessions also collects variants: thirteen lessons that each describe one way
a compound shell command trips an approval prompt are thirteen different
claims and one rule. Left alone they compete with each other for a briefing
slot, and the fact that many sessions arrived at the same rule independently
is never counted.

``memee consolidate`` takes each embedding cluster of at least
``MEMEE_CONSOLIDATE_MIN_SIZE`` (3) variants and asks the local LLM whether
one rule covers them. If it does:

* a new memory holds the rule (``pattern`` or ``anti_pattern``, source
  ``llm``), with ``context["consolidated_from"]`` and
  ``context["derivations"]`` = distinct sessions / days / projects its
  members came from;
* each member keeps its body and stays searchable, gets
  ``context["consolidated_into"]`` and leaves the briefing (the router skips
  it); nothing is deprecated or rewritten;
* derivations count as evidence: a rule reached in >= 3 sessions on >= 3
  days, or in >= 5 sessions, starts at ``tested`` (:func:`derivation_rung`,
  read by ``confidence.evaluate_maturity``). Higher rungs still need use.

Rules: dry run unless ``apply``; never across realms or sensitivity levels;
decisions are left alone (a newer decision replaces an older one, it is not a
variant of it); personal-realm memories are left alone; in doubt the model
answers "no rule"; a reply that does not parse changes nothing; a cluster
judged "no rule" is not asked again until its membership changes.
``memee consolidate undo <rule>`` puts the members back.

The nightly dream runs :func:`consolidate_if_alive`, capped by
``MEMEE_CONSOLIDATE_MAX_PER_RUN`` (5 clusters); ``MEMEE_DREAM_CONSOLIDATE=0``
turns that pass off. ``call_llm`` is the monkeypatch seam for tests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

logger = logging.getLogger("memee.consolidate")

MIN_COS_DEFAULT = 0.80
MIN_SIZE_DEFAULT = 3
MAX_CLUSTER = 12
EXCERPT_CHARS = 420
MAX_PER_RUN_DEFAULT = 5
RULE_TYPES = ("pattern", "anti_pattern")
MEMBER_TYPES = ("lesson", "anti_pattern", "pattern", "observation")
SEVERITIES = ("low", "medium", "high", "critical")

_SYSTEM = (
    "You maintain a knowledge base of lessons learned at work. You get a "
    "group of notes that look related. Decide whether several of them are "
    "VARIANTS OF ONE RULE: different incidents, wordings or special cases of "
    "the same underlying advice, so that one well-written rule would let a "
    "reader skip all of them.\n"
    "Do NOT write a rule when the notes merely share a topic, product or "
    "tool but give different advice; when they are facts about one project "
    "rather than advice; or when you are unsure. Leave out any note that "
    "does not fit; a rule needs at least {min_size} notes.\n"
    "The rule must state WHEN it applies, WHAT to do and WHY, in 2-5 "
    "sentences, using only what the notes say. Keep concrete identifiers "
    "(commands, error texts, file names) the notes share. Write it in the "
    "language most of the notes use.\n"
    'type is "anti_pattern" for a mistake to avoid (then give trigger = the '
    "situation, consequence = what goes wrong) or \"pattern\" for a way of "
    'working. scope is "general" if the rule would help in an unrelated '
    'project as written, else "project".\n'
    "Reply with JSON only:\n"
    '{{"rule": null}}\n'
    "or\n"
    '{{"rule": {{"members": ["<id>", ...], "type": "pattern" | "anti_pattern", '
    '"title": "<max 90 chars>", "content": "<the rule>", "trigger": "<text>" '
    '| null, "consequence": "<text>" | null, "scope": "general" | "project"}}}}'
)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def min_size() -> int:
    return max(2, _env_int("MEMEE_CONSOLIDATE_MIN_SIZE", MIN_SIZE_DEFAULT))


@dataclass
class ConsolidateReport:
    clusters: int = 0
    asked: int = 0
    rules: int = 0
    members_folded: int = 0
    no_rule: int = 0
    unparsed: int = 0
    failed: int = 0
    applied: bool = False
    rows: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def call_llm(messages: list[dict], *, endpoint=None, timeout: float | None = None) -> str:
    """One chat completion on the session-LLM endpoint (test seam)."""
    from memee.engine import session_llm

    return session_llm.call_llm(messages, endpoint=endpoint, timeout=timeout)


def _ctx(m) -> dict:
    return m.context if isinstance(m.context, dict) else {}


def _vector(m):
    emb = m.embedding
    if emb is None:
        return None
    if isinstance(emb, (str, bytes)):
        try:
            emb = json.loads(emb)
        except (TypeError, ValueError):
            return None
    try:
        vec = [float(x) for x in emb]
    except (TypeError, ValueError):
        return None
    return vec or None


def eligible(session: Session) -> list:
    """Active memories that may become a member of a rule."""
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.staging import active_memories

    q = active_brain(active_memories(session.query(Memory))).filter(
        Memory.deprecated_at.is_(None),
        Memory.type.in_(MEMBER_TYPES),
    ).order_by(Memory.created_at.asc())
    out = []
    for m in q:
        ctx = _ctx(m)
        if m.scope == "team":
            continue
        if ctx.get("consolidated_into") or ctx.get("consolidated_from"):
            continue
        if (getattr(m, "realm", None) or "") == "personal":
            continue
        if {str(t).lower() for t in (m.tags or [])} & {"consolidated", "index"}:
            continue
        if getattr(m, "has_conflict", False):
            continue
        out.append(m)
    return out


def _signature(members: list) -> str:
    ids = ",".join(sorted(m.id for m in members))
    return hashlib.sha256(ids.encode()).hexdigest()[:16]


def find_clusters(session: Session, *, min_cos: float | None = None,
                  size: int | None = None) -> list[list]:
    """Star clusters: a seed and its neighbours at cosine >= ``min_cos``.

    Stars, not transitive chains (A~B~C~… links unrelated topics at 0.8).
    The busiest seed goes first; a memory belongs to one cluster. Members
    share the seed's realm, sensitivity and vector size. Seed first, then by
    similarity; at most ``MAX_CLUSTER``.
    """
    import numpy as np

    min_cos = _env_float("MEMEE_CONSOLIDATE_MIN_COS", MIN_COS_DEFAULT) if min_cos is None else min_cos
    size = min_size() if size is None else size
    rows, vecs = [], []
    dim = None
    for m in eligible(session):
        v = _vector(m)
        if v is None:
            continue
        if dim is None:
            dim = len(v)
        if len(v) != dim:
            continue
        rows.append(m)
        vecs.append(v)
    if len(rows) < size:
        return []
    mat = np.asarray(vecs, dtype=np.float32)
    mat /= np.linalg.norm(mat, axis=1, keepdims=True) + 1e-9
    sim = mat @ mat.T
    np.fill_diagonal(sim, 0.0)
    for i, a in enumerate(rows):
        for j, b in enumerate(rows):
            if j > i and (a.realm != b.realm or a.sensitivity != b.sensitivity):
                sim[i, j] = sim[j, i] = 0.0
    free = np.ones(len(rows), dtype=bool)
    clusters: list[list] = []
    while True:
        adj = (sim >= min_cos) & free[None, :] & free[:, None]
        degree = adj.sum(axis=1)
        seed = int(degree.argmax())
        if degree[seed] + 1 < size:
            break
        neigh = [int(j) for j in np.where(adj[seed])[0]]
        neigh.sort(key=lambda j: -float(sim[seed, j]))
        members = [seed] + neigh[: MAX_CLUSTER - 1]
        for j in members:
            free[j] = False
        clusters.append([rows[j] for j in members])
    return clusters


def _excerpt(text: str, limit: int = EXCERPT_CHARS) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def build_messages(cluster: list) -> list[dict]:
    from memee.redaction import redact_secrets

    notes = [{
        "id": m.id[:8],
        "type": m.type,
        "title": redact_secrets(_excerpt(m.title or "", 200)),
        "content": redact_secrets(_excerpt(m.content or "")),
    } for m in cluster]
    return [
        {"role": "system", "content": _SYSTEM.format(min_size=min_size())},
        {"role": "user", "content": "Notes:\n" + json.dumps(notes, ensure_ascii=False, indent=1)},
    ]


def parse_rule(reply: str, cluster: list):
    """``None`` = unparseable; ``False`` = the model said no rule; else a dict
    with ``members`` (Memory rows), ``type``, ``title``, ``content``,
    ``trigger``, ``consequence``, ``scope``."""
    from memee.engine.llm_extract import extract_json

    raw = extract_json(reply or "")
    if not isinstance(raw, dict) or "rule" not in raw:
        return None
    rule = raw["rule"]
    if rule is None or rule is False:
        return False
    if not isinstance(rule, dict):
        return None
    by_short = {m.id[:8]: m for m in cluster}
    members, seen = [], set()
    for mid in rule.get("members") or []:
        m = by_short.get(str(mid).strip()[:8])
        if m is not None and m.id not in seen:
            seen.add(m.id)
            members.append(m)
    title = " ".join(str(rule.get("title") or "").split())[:200]
    content = str(rule.get("content") or "").strip()
    if len(members) < min_size() or len(title) < 10 or len(content) < 40:
        return False
    rtype = str(rule.get("type") or "").strip().lower()
    if rtype not in RULE_TYPES:
        rtype = "pattern"
    trigger = rule.get("trigger")
    consequence = rule.get("consequence")
    trigger = trigger.strip() if isinstance(trigger, str) else ""
    consequence = consequence.strip() if isinstance(consequence, str) else ""
    if rtype == "anti_pattern" and not (trigger and consequence):
        rtype = "pattern"
    scope = "general" if str(rule.get("scope") or "").strip().lower() == "general" else "project"
    # Evidence overrides the label: a rule whose variants come from no
    # project, or from several, is not one project's detail.
    if scope == "project":
        linked = {pm.project_id for m in members for pm in (m.projects or [])}
        if len(linked) != 1:
            scope = "general"
    return {
        "members": members, "type": rtype, "title": title, "content": content,
        "trigger": trigger, "consequence": consequence,
        "scope": scope,
    }


def derivations(members: list) -> dict:
    """Distinct sessions, days and projects the members came from. A member
    with no recorded session counts as its own."""
    sessions = {(m.source_session or f"mem:{m.id}") for m in members}
    days = {m.created_at.date().isoformat() for m in members if m.created_at}
    projects = {pm.project_id for m in members for pm in (m.projects or [])}
    return {"sessions": len(sessions), "days": len(days), "projects": len(projects),
            "members": len(members)}


def derivation_rung(memory) -> str | None:
    """``"tested"`` when a rule was derived in enough independent sessions on
    enough days (``MEMEE_CONSOLIDATE_TESTED_SESSIONS`` / ``_DAYS``, both 3), or
    in ``MEMEE_CONSOLIDATE_TESTED_SESSIONS_ANY_DAY`` (5) sessions; ``None``
    otherwise. Never more than ``tested``: higher rungs need use."""
    ctx = memory.context if isinstance(getattr(memory, "context", None), dict) else None
    if not ctx or not ctx.get("consolidated_from"):
        return None
    d = ctx.get("derivations")
    if not isinstance(d, dict):
        return None
    try:
        sessions, days = int(d.get("sessions", 0)), int(d.get("days", 0))
    except (TypeError, ValueError):
        return None
    if (sessions >= _env_int("MEMEE_CONSOLIDATE_TESTED_SESSIONS", 3)
            and days >= _env_int("MEMEE_CONSOLIDATE_TESTED_DAYS", 3)):
        return "tested"
    # A backlog drained in one night stamps every lesson with the same day;
    # enough independent sessions stand without the spread.
    many = _env_int("MEMEE_CONSOLIDATE_TESTED_SESSIONS_ANY_DAY", 5)
    if many and sessions >= many:
        return "tested"
    return None


def _severity(members: list) -> str:
    best = 1
    for m in members:
        ap = getattr(m, "anti_pattern", None)
        sev = getattr(ap, "severity", None)
        if sev in SEVERITIES:
            best = max(best, SEVERITIES.index(sev))
    # A rule written by a model never starts as an always-on critical line.
    return SEVERITIES[min(best, SEVERITIES.index("high"))]


def _create_rule(session: Session, rule: dict):
    from memee.engine.tag_index import sync_memory_tags
    from memee.provenance import stamp
    from memee.redaction import redact_secrets
    from memee.storage.audit import ACTION_CONSOLIDATE, log_event
    from memee.storage.models import AntiPattern, Memory, ProjectMemory

    members = rule["members"]
    seed = members[0]
    tag_counts = Counter(str(t).lower() for m in members for t in (m.tags or []))
    tags = [t for t, n in tag_counts.most_common(6) if n >= 2] or \
        [t for t, _ in tag_counts.most_common(3)] or ["rule"]
    deriv = derivations(members)
    mem = Memory(
        type=rule["type"],
        title=redact_secrets(rule["title"]),
        content=redact_secrets(rule["content"]),
        tags=tags,
        source_type="llm",
        organization_id=seed.organization_id,
        scope=seed.scope,
        realm=seed.realm,
        sensitivity=seed.sensitivity,
        context={
            "consolidated_from": [m.id for m in members],
            "derivations": deriv,
            "applies_to": rule["scope"],
            "applies_to_by": "consolidate",
        },
    )
    rung = derivation_rung(mem)
    if rung:
        mem.maturity = rung
    stamp(mem, default_agent="consolidate")
    session.add(mem)
    session.flush()
    sync_memory_tags(session, mem)
    if rule["type"] == "anti_pattern":
        session.add(AntiPattern(
            memory_id=mem.id, severity=_severity(members),
            trigger=redact_secrets(rule["trigger"])[:500],
            consequence=redact_secrets(rule["consequence"])[:500],
            alternative="",
        ))
    if rule["scope"] == "project":
        for pid in sorted({pm.project_id for m in members for pm in (m.projects or [])}):
            session.add(ProjectMemory(project_id=pid, memory_id=mem.id))
    try:
        from memee.engine.embeddings import embed_memory_text

        vec = embed_memory_text(mem.title, mem.content, tags)
        if vec:
            mem.embedding = vec
    except Exception as exc:  # the nightly backfill embeds it otherwise
        logger.info("consolidate: rule not embedded yet: %s", exc)
    log_event(session, ACTION_CONSOLIDATE, mem, actor_agent="consolidate")
    from memee.storage.models import fresh_context

    for m in members:
        ctx = fresh_context(session, m.id)
        ctx["consolidated_into"] = mem.id
        ctx.pop("consolidate_checked", None)
        m.context = ctx
        log_event(session, ACTION_CONSOLIDATE, m, actor_agent="consolidate")
    return mem


def consolidate(
    session: Session,
    *,
    apply: bool = False,
    limit: int = 0,
    min_cos: float | None = None,
    endpoint=None,
    timeout: float | None = None,
    progress=None,
    max_seconds: float = 0,
) -> ConsolidateReport:
    """Ask about up to ``limit`` clusters (0 = all). Commits per cluster when
    ``apply``; no new cluster starts once ``max_seconds`` is spent."""
    import time

    started = time.monotonic()
    report = ConsolidateReport(applied=apply)
    clusters = find_clusters(session, min_cos=min_cos)
    report.clusters = len(clusters)
    for cluster in clusters:
        if limit and report.asked + report.failed + report.unparsed >= limit:
            break
        if max_seconds and time.monotonic() - started >= max_seconds:
            break
        sig = _signature(cluster)
        if _ctx(cluster[0]).get("consolidate_checked") == sig:
            continue
        try:
            reply = call_llm(build_messages(cluster), endpoint=endpoint, timeout=timeout)
        except Exception as exc:
            report.failed += 1
            logger.info("consolidate: cluster failed: %s", exc)
            continue
        rule = parse_rule(reply, cluster)
        if rule is None:
            report.unparsed += 1
            continue
        report.asked += 1
        row = {"seed": cluster[0].id[:8], "size": len(cluster),
               "titles": [(m.title or "")[:90] for m in cluster]}
        if rule is False:
            report.no_rule += 1
            row["rule"] = None
            if apply:
                from memee.storage.models import fresh_context

                ctx = fresh_context(session, cluster[0].id)
                ctx["consolidate_checked"] = sig
                cluster[0].context = ctx
                session.commit()
        else:
            report.rules += 1
            report.members_folded += len(rule["members"])
            row.update({
                "rule": rule["title"], "type": rule["type"], "scope": rule["scope"],
                "content": rule["content"],
                "members": [m.id[:8] for m in rule["members"]],
                "member_titles": [(m.title or "")[:90] for m in rule["members"]],
                "derivations": derivations(rule["members"]),
            })
            if apply:
                mem = _create_rule(session, rule)
                row["rule_id"] = mem.id[:8]
                session.commit()
        report.rows.append(row)
        if progress is not None:
            progress(report)
    return report


def undo(session: Session, rule) -> int:
    """Deprecate a consolidated rule and return its members to the briefing.
    Returns the number of members released."""
    from memee.engine.lifecycle import deprecate_memory
    from memee.storage.audit import ACTION_CONSOLIDATE_UNDO, log_event
    from memee.storage.models import Memory

    ids = _ctx(rule).get("consolidated_from")
    if not ids:
        raise ValueError("not a consolidated rule")
    released = 0
    for mid in ids:
        m = session.get(Memory, mid)
        if m is None or _ctx(m).get("consolidated_into") != rule.id:
            continue
        ctx = dict(_ctx(m))
        ctx.pop("consolidated_into", None)
        m.context = ctx
        log_event(session, ACTION_CONSOLIDATE_UNDO, m, actor_agent="consolidate")
        released += 1
    deprecate_memory(session, rule, "consolidation undone")
    return released


def live_endpoint():
    from memee.engine import scope_label

    return scope_label.live_endpoint()


def dream_enabled() -> bool:
    return os.environ.get("MEMEE_DREAM_CONSOLIDATE", "1") not in ("0", "false", "no")


def consolidate_if_alive(session: Session, *, max_seconds: float = 900) -> dict:
    """Unattended pass: up to ``MEMEE_CONSOLIDATE_MAX_PER_RUN`` clusters on a
    live endpoint. ``{"endpoint_down": True}`` when none answers."""
    cap = _env_int("MEMEE_CONSOLIDATE_MAX_PER_RUN", MAX_PER_RUN_DEFAULT)
    if not cap:
        return {"endpoint_down": False, "rules": 0, "folded": 0}
    pending = [c for c in find_clusters(session)
               if _ctx(c[0]).get("consolidate_checked") != _signature(c)]
    if not pending:
        return {"endpoint_down": False, "rules": 0, "folded": 0}
    ep = live_endpoint()
    if ep is None:
        return {"endpoint_down": True, "rules": 0, "folded": 0}
    rep = consolidate(session, apply=True, limit=cap, endpoint=ep,
                      max_seconds=max_seconds)
    return {"endpoint_down": False, "rules": rep.rules, "folded": rep.members_folded,
            "titles": [r["rule"] for r in rep.rows if r.get("rule")]}
