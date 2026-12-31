"""A newer decision replaces an older one, explicitly.

Age never retires a decision (``lifecycle.is_durable``), so without this an
overruled one keeps answering questions next to the one that overruled it.
``mark`` leaves the old text in place and searchable (it is the history of the
choice) but takes it out of circulation: ``context["superseded_by"]`` ranks it
far below in search and keeps it out of briefings, the persona and the
gateway. A ``supersedes`` edge and an audit row record who did it; ``undo``
reverses it.

Three ways in: ``decision_record(replaces=…)`` / ``memee decide --replaces``
at the moment of the decision, ``memee supersede NEW OLD`` by hand, and the
nightly scan, which only *asks*: a pair a local model calls replaced becomes
the interview's question of the day. The model is wrong too often to retire a
decision on its own word.
"""

from __future__ import annotations

import logging
import os

from sqlalchemy.orm import Session

logger = logging.getLogger("memee.supersede")

SCAN_MIN_COS = 0.80
SIMILAR_MIN_COS = 0.72

_SYSTEM = (
    "Two decisions from one project, OLD and NEW. Does NEW replace OLD, so that "
    "someone who follows OLD today would do the wrong thing? A decision about "
    "a different feature, a detail added on top, or a next step that leaves "
    'OLD valid is "no". When unsure answer "no".\n'
    'Reply with JSON only: {"replaced": "yes" | "no", "old_says": "<the part '
    'of OLD that no longer holds>", "new_says": "<what NEW says instead>"}'
)


def call_llm(messages: list[dict], *, endpoint=None, timeout: float | None = None) -> str:
    """Test seam."""
    from memee.engine import session_llm

    return session_llm.call_llm(messages, endpoint=endpoint, timeout=timeout, think=False)


def superseded_by(memory) -> str | None:
    """Id of the memory that replaced this one, or ``None``."""
    ctx = getattr(memory, "context", None)
    return (ctx.get("superseded_by") or None) if isinstance(ctx, dict) else None


def out_of_circulation(memory) -> bool:
    """Another memory speaks for this one: a consolidated rule or a newer
    decision. Briefings, the persona and the gateway skip it."""
    ctx = getattr(memory, "context", None)
    return isinstance(ctx, dict) and bool(
        ctx.get("consolidated_into") or ctx.get("superseded_by")
    )


def _set(memory, **changes) -> None:
    ctx = dict(memory.context) if isinstance(memory.context, dict) else {}
    for key, value in changes.items():
        if value is None:
            ctx.pop(key, None)
        else:
            ctx[key] = value
    memory.context = ctx


def _edge(session: Session, new_id: str, old_id: str):
    from memee.storage.models import MemoryConnection

    return session.get(MemoryConnection, (new_id, old_id))


def mark(session: Session, new, old, *, actor: str = "") -> bool:
    """``new`` replaces ``old``. False when that makes no sense (the same
    memory, already so, or a circle). The caller commits."""
    from memee.storage.audit import ACTION_SUPERSEDE, log_event
    from memee.storage.models import Memory, MemoryConnection

    if new.id == old.id or superseded_by(old) == new.id:
        return False
    seen, step = {old.id}, new
    while step is not None:
        if step.id in seen:
            return False
        seen.add(step.id)
        nxt = superseded_by(step)
        step = session.get(Memory, nxt) if nxt else None
    _set(old, superseded_by=new.id)
    old.has_conflict = False
    edge = _edge(session, new.id, old.id)
    if edge is None:
        session.add(MemoryConnection(
            source_id=new.id, target_id=old.id,
            relationship_type="supersedes", strength=1.0,
        ))
    else:
        edge.relationship_type, edge.strength = "supersedes", 1.0
    log_event(session, ACTION_SUPERSEDE, old, actor_agent=actor)
    return True


def undo(session: Session, old, *, actor: str = "") -> bool:
    """Put a replaced decision back into circulation. The caller commits."""
    from memee.storage.audit import ACTION_SUPERSEDE_UNDO, log_event

    new_id = superseded_by(old)
    if not new_id:
        return False
    _set(old, superseded_by=None)
    edge = _edge(session, new_id, old.id)
    if edge is not None and edge.relationship_type == "supersedes":
        edge.relationship_type, edge.strength = "related_to", 0.5
    log_event(session, ACTION_SUPERSEDE_UNDO, old, actor_agent=actor)
    return True


def mark_from_ids(session: Session, new, ids: str, *, actor: str = "") -> dict:
    """Apply a comma-separated id list; report what was not usable."""
    from memee.engine.citations import resolve

    done, unknown = [], []
    for raw in (x.strip() for x in (ids or "").split(",")):
        if not raw:
            continue
        old = resolve(session, raw)
        if old is not None and (
            superseded_by(old) == new.id or mark(session, new, old, actor=actor)
        ):
            done.append({"id": old.id, "title": old.title})
        else:
            unknown.append(raw)
    return {"replaced": done, "not_replaced": unknown}


def _decisions(session: Session) -> list:
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory, MemoryType
    from memee.storage.staging import active_memories

    rows = active_brain(active_memories(session.query(Memory))).filter(
        Memory.type == MemoryType.DECISION.value, Memory.deprecated_at.is_(None),
    ).all()
    return [m for m in rows if not out_of_circulation(m)]


def _vector(memory):
    import numpy as np

    v = memory.embedding
    if not isinstance(v, list) or not v:
        return None
    a = np.asarray(v, dtype=np.float32)
    n = float(np.linalg.norm(a))
    return a / n if n else None


def _same_project(a, b) -> bool:
    """Both linked, and to one product: a guess across projects is noise."""
    from memee.storage.projects import merge_crosses_projects

    return bool(a.projects) and bool(b.projects) and not merge_crosses_projects(a, b)


def similar_older(session: Session, memory, *, limit: int = 3) -> list:
    """Live decisions of the same project close to ``memory``, closest first."""
    v = _vector(memory)
    if v is None:
        return []
    hits = []
    for m in _decisions(session):
        w = _vector(m) if m.id != memory.id else None
        if w is None or w.shape != v.shape:
            continue
        cos = float(v @ w)
        if cos >= SIMILAR_MIN_COS and _same_project(memory, m):
            hits.append((cos, m))
    hits.sort(key=lambda x: -x[0])
    return [m for _, m in hits[:limit]]


def pairs(session: Session) -> list[tuple]:
    """``(old, new)`` decision pairs worth a question, closest first, without
    those already looked at."""
    import numpy as np

    rows = [(m, _vector(m)) for m in _decisions(session)]
    dim = max((len(v) for _, v in rows if v is not None), default=0)
    rows = [(m, v) for m, v in rows if v is not None and len(v) == dim]
    if len(rows) < 2:
        return []
    mat = np.stack([v for _, v in rows])
    sims = mat @ mat.T
    out = []
    for i, j in zip(*np.where(np.triu(sims, 1) >= SCAN_MIN_COS)):
        a, b = rows[int(i)][0], rows[int(j)][0]
        if a.created_at is None or b.created_at is None:
            continue
        old, new = (a, b) if a.created_at <= b.created_at else (b, a)
        if old.id[:8] in ((new.context or {}).get("supersede_checked") or []):
            continue
        if _same_project(old, new):
            out.append((float(sims[i, j]), old, new))
    out.sort(key=lambda x: -x[0])
    return [(old, new) for _, old, new in out]


def judge(old, new, *, endpoint=None, timeout: float | None = None) -> dict | None:
    """The model's verdict, or ``None`` when it gave none."""
    from memee.engine.llm_extract import extract_json
    from memee.redaction import redact_secrets

    def show(label, m):
        return f"{label} ({m.created_at:%Y-%m-%d}): {m.title}\n{(m.content or '')[:1500]}"

    reply = call_llm([
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": redact_secrets(
            show("OLD", old) + "\n\n" + show("NEW", new))},
    ], endpoint=endpoint, timeout=timeout)
    raw = extract_json(reply or "")
    if not isinstance(raw, dict) or str(raw.get("replaced")).lower() not in ("yes", "no"):
        return None
    return {"replaced": str(raw["replaced"]).lower() == "yes",
            "old_says": str(raw.get("old_says") or "")[:200],
            "new_says": str(raw.get("new_says") or "")[:200]}


def scan(session: Session, *, apply: bool = False, limit: int = 0, endpoint=None,
         timeout: float | None = None) -> list[dict]:
    """Judge unseen pairs. ``apply`` remembers them and turns each "replaced"
    into an open contradiction, which the interview asks about."""
    from memee.storage.models import MemoryConnection

    out = []
    for old, new in pairs(session)[:limit or None]:
        try:
            verdict = judge(old, new, endpoint=endpoint, timeout=timeout)
        except Exception as exc:
            logger.info("supersede: judge failed: %s", exc)
            continue
        if verdict is None:
            continue
        out.append({"old": old.id[:8], "old_title": old.title, "new": new.id[:8],
                    "new_title": new.title, **verdict})
        if not apply:
            continue
        done = list((new.context or {}).get("supersede_checked") or [])
        _set(new, supersede_checked=done + [old.id[:8]])
        if verdict["replaced"]:
            old.has_conflict = True
            edge = _edge(session, new.id, old.id)
            if edge is None:
                session.add(MemoryConnection(
                    source_id=new.id, target_id=old.id,
                    relationship_type="contradicts", strength=0.8,
                ))
            else:
                edge.relationship_type = "contradicts"
        session.commit()
    return out


def dream_pass(session: Session) -> int:
    """Nightly scan on a live endpoint; pairs flagged for the user."""
    from memee.engine.scope_label import live_endpoint

    try:
        cap = max(0, int(os.environ.get("MEMEE_SUPERSEDE_MAX_PER_RUN", "20")))
    except ValueError:
        cap = 20
    if not cap or not pairs(session):
        return 0
    ep = live_endpoint()
    if ep is None:
        return 0
    return sum(r["replaced"] for r in scan(session, apply=True, limit=cap, endpoint=ep))
