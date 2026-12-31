"""REST API v1 — the write surface.

``api_v1.py`` is GET-only and unauthenticated on loopback, which is fine
for a dashboard reading its own machine. This module is the other half:
record, validate, invalidate, park a context, retire a memory — the same
operations the MCP tools expose, for callers that speak HTTP and nothing
else (a browser extension, a CI job, a harness with no MCP client).

Auth
----

Every route here requires ``Authorization: Bearer <MEMEE_TOKEN>``, the
same token the MCP HTTP transport uses.

* ``MEMEE_TOKEN`` unset  → **403** on every write, with the reason. The
  read surface keeps working. A memory store that accepts anonymous
  writes because nobody configured a token is worse than one that
  refuses to: silence would look like it worked.
* Token set, header missing or wrong → **401** + ``WWW-Authenticate``.

The comparison is ``hmac.compare_digest`` — the same constant-time path
:class:`memee.serve_http.BearerAuthMiddleware` uses.

Provenance
----------

Writes are stamped ``source_agent = "rest"`` unless the caller identifies
itself with ``X-Memee-Agent``; ``X-Memee-Session`` fills ``source_session``.
Every route logs an :class:`~memee.storage.models.AuditEvent` with
``client="rest"`` in the same transaction as the change it describes.
"""

from __future__ import annotations

import hmac
import os
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from memee.api.routes.api_v1 import get_db

router = APIRouter(tags=["write"])

TOKEN_ENV = "MEMEE_TOKEN"

#: Marks rows written over HTTP when the caller sends no ``X-Memee-Agent``.
DEFAULT_AGENT = "rest"
AUDIT_CLIENT = "rest"

_UNCONFIGURED = (
    "Write endpoints are disabled: MEMEE_TOKEN is not set on the server. "
    "Start the API with MEMEE_TOKEN=<secret> memee api, then send "
    "Authorization: Bearer <secret>. The GET endpoints are unaffected."
)


# ── auth ──


def _configured_token() -> str:
    return (os.environ.get(TOKEN_ENV) or "").strip()


def require_write_auth(request: Request) -> str:
    """FastAPI dependency guarding every write route.

    Returns the caller's agent label so routes can stamp provenance
    without re-reading headers.
    """
    token = _configured_token()
    if not token:
        raise HTTPException(status_code=403, detail=_UNCONFIGURED)

    raw = (request.headers.get("authorization") or "").strip()
    scheme, _, presented = raw.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        presented.strip(), token
    ):
        raise HTTPException(
            status_code=401,
            detail="Send Authorization: Bearer <MEMEE_TOKEN>.",
            headers={"WWW-Authenticate": 'Bearer realm="memee"'},
        )
    return (request.headers.get("x-memee-agent") or "").strip() or DEFAULT_AGENT


def _provenance(
    agent: str,
    x_memee_session: str | None = None,
) -> tuple[str, str]:
    return agent or DEFAULT_AGENT, (x_memee_session or "").strip()


# ── request bodies ──


class MemoryIn(BaseModel):
    """One durable lesson, on its way through the quality gate."""

    type: str = Field(default="pattern", description="pattern|decision|anti_pattern|lesson|observation")
    title: str = Field(description="≥10 chars — the gate rejects shorter")
    content: str = Field(description="≥15 chars, and must say WHY/WHEN")
    tags: list[str] = Field(default_factory=list)
    project_path: str = Field(default="", description="links the memory to a known project")
    context: dict[str, Any] = Field(default_factory=dict)
    model: str = Field(default="", description="source model label")
    is_authoritative: bool = Field(default=False, description="policy/constraint — always briefed")


class ValidationIn(BaseModel):
    evidence: str = Field(default="", description="what proved it")
    project_path: str = ""
    model: str = ""


class InvalidationIn(BaseModel):
    reason: str = Field(description="why it did not hold — required")
    project_path: str = ""


class ContextIn(BaseModel):
    """Unfinished work. No gate, no scoring — see engine/context_store.py."""

    title: str
    content: str
    project: str = ""


class ProfileFactIn(BaseModel):
    """One named fact about the user (F2). Keyed by ``topic`` — upsert in place."""

    topic: str = Field(description="the fact's key; re-posting a topic overwrites it")
    content: str = Field(description="the fact itself")
    pinned: bool | None = Field(
        default=None,
        description="pin into every briefing's 'About you'; None leaves an update's pin untouched",
    )


class EpisodeIn(BaseModel):
    """One event on the timeline (F2). No gate, no scoring — see engine/episodes.py."""

    title: str = Field(description="what happened — required")
    summary: str = ""
    detail: str = ""
    project: str = ""
    outcome: str = ""
    realm: str = Field(
        default="",
        description="professional|personal|project; blank = classified from content (personal-defaulting)",
    )


class ImportIn(BaseModel):
    """Historical import request (see engine/import_history.py, docs/import-history.md)."""

    source: str = Field(description="chatgpt|claude|claude-code|generic|json")
    path: str = Field(default="", description="export file/folder; blank for claude-code auto-discovery")
    commit: bool = Field(default=False, description="False = dry-run (counts only); True = write")
    active: bool = Field(default=False, description="True = skip staging, write live")
    limit: int | None = None
    project: str = ""


# ── helpers ──


def _resolve_memory(session: Session, memory_id: str):
    from memee.engine.citations import resolve

    memory = resolve(session, memory_id or "")
    if memory is None:
        raise HTTPException(
            status_code=404,
            detail=f"No unique memory matches '{memory_id}'.",
        )
    return memory


def _memory_payload(memory) -> dict:
    return {
        "id": memory.id,
        "type": memory.type,
        "maturity": memory.maturity,
        "title": memory.title,
        "content": memory.content,
        "tags": memory.tags or [],
        "confidence": round(memory.confidence_score, 3),
        "validations": memory.validation_count,
        "projects": memory.project_count,
        "agent": memory.source_agent,
        "created_at": memory.created_at.isoformat() if memory.created_at else None,
    }


def _link_project(session: Session, memory, project_path: str) -> str | None:
    from memee.storage.models import ProjectMemory

    proj_id = _project_id(session, project_path)
    if proj_id is None:
        return None
    session.add(ProjectMemory(project_id=proj_id, memory_id=memory.id))
    from memee.team import recorded_in

    recorded_in(memory, proj_id)
    return proj_id


def _project_id(session: Session, project_path: str) -> str | None:
    """Existing project for ``project_path`` (path or name). The REST server's
    cwd is meaningless to a client, so a relative value never resolves."""
    from memee.storage.projects import find_project

    if not project_path:
        return None
    proj = find_project(session, project_path, allow_relative=False)
    return proj.id if proj else None


# ── routes ──


@router.post("/memories", status_code=201)
def record_memory(
    body: MemoryIn,
    response: Response,
    agent: str = Depends(require_write_auth),
    x_memee_session: str | None = Header(default=None),
    session: Session = Depends(get_db),
):
    """Record a memory through the quality gate.

    The gate's verdict is the response: ``recorded`` (201), ``merged``
    into an existing near-duplicate (200), ``flagged`` for manual review
    (200), or ``rejected`` with the failed checks (422). A rejection is
    an answer, not an error — the caller learns exactly what the gate
    wanted.
    """
    from memee.engine.embeddings import write_time_embedding_ok
    from memee.engine.quality_gate import merge_duplicate, run_quality_gate
    from memee.storage.realms import is_hard_blocked

    # Hard blocklist FIRST — identity documents, card numbers, credentials
    # are refused at every write surface (CLI record/capture, MCP, profile),
    # and this one had skipped it: a passport number POSTed here (e.g. via
    # the "Send to Memee" macOS Service) was stored verbatim.
    if is_hard_blocked(f"{body.title}\n{body.content}"):
        response.status_code = 422
        return {
            "status": "rejected",
            "issues": ["hard_blocked: identity document / payment card / "
                       "credential material is never stored"],
        }
    from memee.engine.tag_index import sync_memory_tags
    from memee.provenance import stamp
    from memee.storage.audit import ACTION_RECORD, log_event
    from memee.storage.models import Memory

    agent_label, session_label = _provenance(agent, x_memee_session)
    tags = [t.strip() for t in body.tags if t and t.strip()]

    # The REST API is a long-lived server (``memee api`` enables write-time
    # embedding at startup) — ``write_time_embedding_ok()`` only turns this
    # off if an operator explicitly set MEMEE_EMBED_AT_WRITE=0.
    gate = run_quality_gate(
        session, body.title, body.content, tags, body.type, source="llm",
        check_semantic=write_time_embedding_ok(),
    )

    if not gate.accepted and gate.merged:
        existing = session.get(Memory, gate.merged_id)
        if existing is not None:
            merge_duplicate(
                session,
                existing,
                body.content,
                tags,
                new_title=body.title,
                similarity=gate.dedup_similarity,
            )
            response.status_code = 200
            return {
                "status": "merged",
                "similarity": round(gate.dedup_similarity, 3),
                "memory": _memory_payload(existing),
            }

    if not gate.accepted and gate.flagged:
        response.status_code = 200
        return {
            "status": "flagged",
            "reason": gate.reason,
            "candidate_id": gate.merged_id,
            "similarity": round(gate.dedup_similarity, 3),
            "issues": gate.issues,
        }

    if not gate.accepted:
        response.status_code = 422
        return {"status": "rejected", "issues": gate.issues}

    memory = Memory(
        type=body.type,
        title=body.title,
        content=body.content,
        tags=tags,
        context=body.context or {},
        source_model=body.model or None,
        confidence_score=gate.initial_confidence,
        source_type=gate.source_type,
        quality_score=gate.quality_score,
        is_authoritative=bool(body.is_authoritative),
    )
    if gate.embedding:
        memory.embedding = gate.embedding
    stamp(memory, agent=agent_label, session=session_label, default_agent=DEFAULT_AGENT)
    # F4: a Pro brain with the personal realm OFF must not store personal content
    # even through the token-gated REST surface. Classify then gate before add.
    from memee import plugins

    plugins.classify_memory(memory)
    allowed, reason = plugins.check_write_allowed(memory, session)
    if not allowed:
        response.status_code = 422
        return {"status": "rejected", "issues": [reason or "realm not allowed"]}
    session.add(memory)
    session.flush()

    sync_memory_tags(session, memory)
    _link_project(session, memory, body.project_path)
    log_event(
        session,
        ACTION_RECORD,
        memory,
        actor_agent=agent_label,
        actor_session=session_label,
        client=AUDIT_CLIENT,
    )
    session.commit()

    return {"status": "recorded", "memory": _memory_payload(memory)}


@router.post("/memories/{memory_id}/validate")
def validate_memory(
    memory_id: str,
    body: ValidationIn,
    agent: str = Depends(require_write_auth),
    x_memee_session: str | None = Header(default=None),
    session: Session = Depends(get_db),
):
    """Confirm a memory held here. Raises confidence, may promote maturity."""
    from memee.engine.confidence import update_confidence
    from memee.storage.audit import ACTION_VALIDATE, log_event
    from memee.storage.models import MemoryValidation

    agent_label, session_label = _provenance(agent, x_memee_session)
    memory = _resolve_memory(session, memory_id)
    project_id = _project_id(session, body.project_path)

    session.add(
        MemoryValidation(
            memory_id=memory.id,
            project_id=project_id,
            validated=True,
            evidence=body.evidence,
            validator_model=body.model or None,
        )
    )
    old_maturity = memory.maturity
    new_score = update_confidence(
        memory, validated=True, project_id=project_id, model_name=body.model or None
    )
    memory.last_validated_at = datetime.now(timezone.utc)

    log_event(
        session,
        ACTION_VALIDATE,
        memory,
        actor_agent=agent_label,
        actor_session=session_label,
        client=AUDIT_CLIENT,
    )
    session.commit()

    return {
        "status": "validated",
        "memory_id": memory.id,
        "confidence": round(new_score, 3),
        "maturity_change": f"{old_maturity} -> {memory.maturity}",
    }


@router.post("/memories/{memory_id}/invalidate")
def invalidate_memory(
    memory_id: str,
    body: InvalidationIn,
    agent: str = Depends(require_write_auth),
    x_memee_session: str | None = Header(default=None),
    session: Session = Depends(get_db),
):
    """Report that a memory did not hold. Lowers confidence; may deprecate."""
    from memee.engine.confidence import update_confidence
    from memee.storage.audit import ACTION_INVALIDATE, log_event
    from memee.storage.models import MemoryValidation

    agent_label, session_label = _provenance(agent, x_memee_session)
    memory = _resolve_memory(session, memory_id)
    project_id = _project_id(session, body.project_path)

    session.add(
        MemoryValidation(
            memory_id=memory.id,
            project_id=project_id,
            validated=False,
            evidence=body.reason,
        )
    )
    old_maturity = memory.maturity
    new_score = update_confidence(memory, validated=False, project_id=project_id)

    log_event(
        session,
        ACTION_INVALIDATE,
        memory,
        actor_agent=agent_label,
        actor_session=session_label,
        client=AUDIT_CLIENT,
    )
    session.commit()

    return {
        "status": "invalidated",
        "memory_id": memory.id,
        "confidence": round(new_score, 3),
        "maturity_change": f"{old_maturity} -> {memory.maturity}",
    }


@router.delete("/memories/{memory_id}")
def retire_memory(
    memory_id: str,
    reason: str = Query(default="", description="why it is being retired"),
    purge: bool = Query(
        default=False,
        description="hard-delete the body and everything quoting it — irreversible",
    ),
    agent: str = Depends(require_write_auth),
    x_memee_session: str | None = Header(default=None),
    session: Session = Depends(get_db),
):
    """Deprecate a memory — or, with ``?purge=true``, erase it.

    Deprecation is the normal end of life: the row and its evidence trail
    survive, briefings stop showing it. ``purge=true`` is the GDPR /
    leaked-secret path: the body stops existing and only an audit
    tombstone (carrying its hash) remains.
    """
    from memee.engine.lifecycle import deprecate_memory, purge_memory
    from memee.storage.audit import ACTION_DELETE, log_event

    agent_label, session_label = _provenance(agent, x_memee_session)
    memory = _resolve_memory(session, memory_id)
    resolved_id = memory.id

    if purge:
        # Tombstone first — ``before_hash`` can only be computed while the
        # body still exists (see storage/audit.py).
        log_event(
            session,
            ACTION_DELETE,
            memory,
            actor_agent=agent_label,
            actor_session=session_label,
            client=AUDIT_CLIENT,
        )
        removed = purge_memory(session, memory)
        return {"status": "purged", "memory_id": resolved_id, "removed": removed}

    deprecate_memory(session, memory, reason or f"retired via REST by {agent_label}")
    return {
        "status": "deprecated",
        "memory_id": resolved_id,
        "maturity": memory.maturity,
        "reason": memory.deprecated_reason,
    }


@router.post("/contexts", status_code=201)
def write_context_blob(
    body: ContextIn,
    agent: str = Depends(require_write_auth),
    x_memee_session: str | None = Header(default=None),
    session: Session = Depends(get_db),
):
    """Park in-progress work for the next session to pick up.

    Deliberately bypasses the quality gate: half-finished state is
    exactly what the gate exists to keep out of the knowledge base, and
    exactly what a handoff needs.
    """
    from memee.engine.context_store import describe, write_context

    agent_label, session_label = _provenance(agent, x_memee_session)
    try:
        blob = write_context(
            session,
            body.title,
            body.content,
            project=body.project,
            agent=agent_label,
            client=AUDIT_CLIENT,
            session_id=session_label,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {"status": "written", "context": describe(blob)}


@router.post("/profile", status_code=201)
def set_profile_fact(
    body: ProfileFactIn,
    agent: str = Depends(require_write_auth),
    session: Session = Depends(get_db),
):
    """Create or update a profile fact (upsert by ``topic``).

    A profile fact always lives in the personal realm and carries no
    confidence. Hard-blocklisted content (identity documents, credentials)
    is refused with 422 — the reason is the response.
    """
    from memee.engine.profile import describe, set_fact

    try:
        fact = set_fact(
            session,
            body.topic,
            body.content,
            pinned=body.pinned,
            source=agent,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {"status": "set", "fact": describe(fact)}


@router.delete("/profile/{topic}")
def delete_profile_fact(
    topic: str,
    agent: str = Depends(require_write_auth),
    session: Session = Depends(get_db),
):
    """Delete a profile fact by topic. 404 if no such topic exists."""
    from memee.engine.profile import remove_fact

    if not remove_fact(session, topic):
        raise HTTPException(status_code=404, detail=f"No profile fact for topic '{topic}'.")
    return {"status": "removed", "topic": topic}


@router.post("/episodes", status_code=201)
def record_episode_route(
    body: EpisodeIn,
    agent: str = Depends(require_write_auth),
    session: Session = Depends(get_db),
):
    """Record one episode on the timeline.

    Deliberately bypasses the quality gate — an episode is a record, not a
    claim. PII is redacted and the realm/sensitivity are classified at write
    time; hard-blocklisted content is refused with 422.
    """
    from memee.engine.episodes import describe, record_episode

    try:
        episode = record_episode(
            session,
            body.title,
            body.summary,
            detail=body.detail,
            project=body.project or None,
            outcome=body.outcome or None,
            realm=body.realm or None,
            actor=agent,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {"status": "recorded", "episode": describe(episode)}


_IMPORT_SOURCES = {"chatgpt", "claude", "claude-code", "generic", "json"}


@router.post("/import")
def import_history_route(
    body: ImportIn,
    agent: str = Depends(require_write_auth),
):
    """Import historical memory from an agent export (see docs/import-history.md).

    ``commit=False`` (default) is a dry-run: returns counts, writes nothing.
    ``commit=True`` writes into the staging pen (``active=True`` writes live).
    ``run_import`` manages its own session (commit/rollback), so this route does
    not take one. The path is read on the server (app and api are co-located on
    the user's machine).
    """
    if body.source not in _IMPORT_SOURCES:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown source '{body.source}'. Use one of: {sorted(_IMPORT_SOURCES)}.",
        )
    from memee.engine.import_history import run_import

    try:
        summary = run_import(
            body.source,
            body.path or None,
            commit=body.commit,
            active=body.active,
            limit=body.limit,
            project=body.project,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return summary.as_dict()
