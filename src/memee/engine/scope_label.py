"""Batch scope labelling: is an old memory one project's detail, or general?

Session-learning labels a new memory at intake
(``Memory.context["applies_to"]`` = ``project`` | ``general``); memories
recorded before that have no label, so a project detail with a generic title
("CLI silently returns wrong output") reads as cross-project knowledge to the
persona and the router. ``memee scope label`` asks the local LLM the same
question for every unlabelled active memory and writes the same field —
:mod:`memee.engine.scope` is the one reader.

Rules:

* dry run unless ``apply=True``; one audit row (``scope_label``) per write;
* in doubt the model is told to answer ``project`` (a wrong ``general`` puts
  a detail into every project's view; a wrong ``project`` only keeps a rule
  at home);
* a ``project`` verdict on an unlinked memory may name a registered project;
  only an exact (normalised) name match adds the ``ProjectMemory`` link;
* a reply that does not parse, or an id that was not asked about, is dropped
  — nothing is ever labelled by default.

The nightly dream runs :func:`label_if_alive` (one probe per endpoint; a down
endpoint writes nothing), capped by ``MEMEE_SCOPE_LABEL_MAX_PER_RUN`` (200)
and a wall-time budget; ``MEMEE_DREAM_SCOPE_LABEL=0`` turns that pass off.

``call_llm`` is the monkeypatch seam for tests (no real LLM there).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

logger = logging.getLogger("memee.scope_label")

BATCH = 8
EXCERPT_CHARS = 320
MAX_PROJECT_NAMES = 80

_SYSTEM = (
    "You sort notes from a personal knowledge base. For each note decide where "
    "it applies:\n"
    '- "project": it describes one specific product, repository, client, '
    "campaign, device or one-off situation (names a file, feature, ticket, "
    "person's decision in one case, a particular build or deployment).\n"
    '- "general": a rule, preference or fact that would help in a DIFFERENT, '
    "unrelated project too, as written.\n"
    'When unsure answer "project". For a "project" note that is not linked to '
    "a project, name the project ONLY if it is clearly one from the list of "
    "known projects (copy the name exactly); otherwise null.\n"
    'Reply with JSON only: {"labels": [{"id": "<id>", "scope": "project" | '
    '"general", "project": "<name>" | null}]}'
)


@dataclass
class LabelReport:
    candidates: int = 0
    asked: int = 0
    labelled_project: int = 0
    labelled_general: int = 0
    linked: int = 0
    unparsed_batches: int = 0
    failed_batches: int = 0
    applied: bool = False
    rows: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def call_llm(messages: list[dict], *, endpoint=None, timeout: float | None = None) -> str:
    """One chat completion on the session-LLM endpoint (test seam)."""
    from memee.engine import session_llm

    return session_llm.call_llm(messages, endpoint=endpoint, timeout=timeout)


def _excerpt(text: str, limit: int = EXCERPT_CHARS) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def candidates(session: Session, limit: int = 0) -> list:
    """Active, readable memories with no scope label, oldest first."""
    from memee.engine.scope import scope_label
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.staging import active_memories

    q = active_brain(active_memories(session.query(Memory))).filter(
        Memory.deprecated_at.is_(None)
    ).order_by(Memory.created_at.asc())
    out = []
    for m in q:
        if scope_label(m) is not None:
            continue
        out.append(m)
        if limit and len(out) >= limit:
            break
    return out


def _project_index(session: Session) -> dict[str, object]:
    """Normalised registered project name -> Project."""
    from memee.engine.router import _norm_ident
    from memee.storage.models import Project

    out: dict[str, object] = {}
    for p in session.query(Project).all():
        key = _norm_ident(p.name or "")
        if len(key) >= 3:
            out.setdefault(key, p)
    return out


def build_messages(batch: list, project_names: list[str], linked: dict) -> list[dict]:
    from memee.redaction import redact_secrets

    notes = []
    for m in batch:
        notes.append({
            "id": m.id[:8],
            "type": m.type,
            "title": redact_secrets(_excerpt(m.title or "", 200)),
            "content": redact_secrets(_excerpt(m.content or "")),
            "tags": [str(t) for t in (m.tags or [])[:8]],
            "linked_project": linked.get(m.id),
        })
    user = (
        "Known projects: " + ", ".join(project_names[:MAX_PROJECT_NAMES]) + "\n\n"
        "Notes:\n" + json.dumps(notes, ensure_ascii=False, indent=1)
    )
    return [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user}]


def parse_labels(reply: str, batch: list) -> dict[str, dict] | None:
    """``{memory_id: {"scope", "project"}}`` for ids that were asked about;
    ``None`` when the reply is not the expected JSON."""
    from memee.engine.llm_extract import extract_json

    raw = extract_json(reply or "")
    if isinstance(raw, dict):
        raw = raw.get("labels")
    if not isinstance(raw, list):
        return None
    by_short = {m.id[:8]: m.id for m in batch}
    out: dict[str, dict] = {}
    for it in raw:
        if not isinstance(it, dict):
            continue
        mid = by_short.get(str(it.get("id") or "").strip()[:8])
        scope = str(it.get("scope") or "").strip().lower()
        if mid is None or scope not in ("project", "general") or mid in out:
            continue
        proj = it.get("project")
        out[mid] = {
            "scope": scope,
            "project": proj.strip() if isinstance(proj, str) and proj.strip() else None,
        }
    return out


def label_scopes(
    session: Session,
    *,
    apply: bool = False,
    limit: int = 0,
    batch_size: int = BATCH,
    endpoint=None,
    timeout: float | None = None,
    progress=None,
    max_seconds: float = 0,
) -> LabelReport:
    """Label unlabelled memories. Commits per batch when ``apply``; no new
    batch starts once ``max_seconds`` (0 = unlimited) is spent."""
    import time

    started = time.monotonic()
    from memee.engine.router import _norm_ident
    from memee.storage.audit import log_event
    from memee.storage.models import ProjectMemory, fresh_context

    report = LabelReport(applied=apply)
    rows = candidates(session, limit)
    report.candidates = len(rows)
    index = _project_index(session)
    names = sorted({p.name for p in index.values() if p.name})
    by_id = {p.id: p.name for p in index.values()}
    for start in range(0, len(rows), max(1, batch_size)):
        if max_seconds and time.monotonic() - started >= max_seconds:
            break
        batch = rows[start:start + max(1, batch_size)]
        linked = {}
        for m in batch:
            ids = [pm.project_id for pm in (m.projects or [])]
            if len(ids) == 1:
                linked[m.id] = by_id.get(ids[0])
        try:
            reply = call_llm(build_messages(batch, names, linked),
                             endpoint=endpoint, timeout=timeout)
        except Exception as exc:
            report.failed_batches += 1
            logger.info("scope label: batch failed: %s", exc)
            continue
        labels = parse_labels(reply, batch)
        if labels is None:
            report.unparsed_batches += 1
            continue
        report.asked += len(batch)
        for m in batch:
            got = labels.get(m.id)
            if got is None:
                continue
            scope = got["scope"]
            link_to = None
            if scope == "project" and not (m.projects or []) and got["project"]:
                link_to = index.get(_norm_ident(got["project"]))
            if scope == "project":
                report.labelled_project += 1
            else:
                report.labelled_general += 1
            report.rows.append({
                "id": m.id[:8], "scope": scope, "title": (m.title or "")[:90],
                "link": getattr(link_to, "name", None),
            })
            if not apply:
                continue
            ctx = fresh_context(session, m.id)
            ctx["applies_to"] = scope
            ctx["applies_to_by"] = "scope_label"
            m.context = ctx
            if link_to is not None:
                session.add(ProjectMemory(project_id=link_to.id, memory_id=m.id))
                report.linked += 1
            log_event(session, "scope_label", m, actor_agent="scope-label")
        if apply:
            session.commit()
        if progress is not None:
            progress(report)
    return report


def live_endpoint():
    """The first configured session-LLM endpoint that answers its probe."""
    from memee.engine import llm_extract, session_llm

    for ep in session_llm.configured_endpoints():
        try:
            if llm_extract.probe_endpoint(ep).ok:
                return ep
        except Exception:  # pragma: no cover - a probe never breaks a caller
            continue
    return None


def dream_enabled() -> bool:
    import os

    return os.environ.get("MEMEE_DREAM_SCOPE_LABEL", "1") not in ("0", "false", "no")


def label_if_alive(session: Session, *, max_seconds: float = 1200) -> dict:
    """Unattended pass: label up to ``MEMEE_SCOPE_LABEL_MAX_PER_RUN`` memories
    on a live endpoint. ``{"endpoint_down": True}`` when none answers."""
    import os

    try:
        cap = max(0, int(os.environ.get("MEMEE_SCOPE_LABEL_MAX_PER_RUN", "200")))
    except ValueError:
        cap = 200
    if not cap or not candidates(session, 1):
        return {"endpoint_down": False, "labelled": 0}
    ep = live_endpoint()
    if ep is None:
        return {"endpoint_down": True, "labelled": 0}
    rep = label_scopes(session, apply=True, limit=cap, endpoint=ep,
                       max_seconds=max_seconds)
    return {
        "endpoint_down": False,
        "labelled": rep.labelled_project + rep.labelled_general,
        "project": rep.labelled_project, "general": rep.labelled_general,
    }
