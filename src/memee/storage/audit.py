"""Audit trail — one helper, called from the write paths that matter.

``AuditEvent`` answers three questions a knowledge base gets asked the
moment somebody depends on it: who wrote this, who changed it, and what
happened to the one that is no longer here. Confidence history already
covers *how sure* Memee is; the audit log covers *who did it*, which is
a different question and the one a compliance review asks first.

Design notes
------------

*Content hashes, not content.* ``before_hash`` / ``after_hash`` are
sha256 of the memory body. That makes "was this edited?" answerable
without the log becoming a second copy of the knowledge base — and it is
what keeps ``memee forget --purge`` honest: after a purge the tombstone
proves a body existed and what its digest was, while the body itself is
gone from every table.

*Hash convention.* ``after_hash`` is the content as of the event.
``before_hash`` is filled only when the event destroyed or replaced
content — so a purge tombstone carries ``before_hash`` and no
``after_hash``, and everything else carries ``after_hash`` alone. An
event with both set describes an edit.

*Never fail the caller.* Auditing is metadata. ``log_event`` adds a row
to the caller's session and lets the caller's own commit carry it, so a
logging bug can never leave a memory half-written; if row construction
itself raises, the exception is swallowed and the write proceeds. A
missing audit row is a bad day; a lost memory is a worse one.
"""

from __future__ import annotations

import hashlib
import os
from typing import Iterable

from sqlalchemy.orm import Session

from memee.storage.models import AuditEvent

# Actions used by the shipped instrumentation. Not an enum on the column
# — a plugin or a future engine should be able to log its own verb
# without a migration — but these are the ones ``memee audit`` and the
# tests know about.
ACTION_RECORD = "record"
ACTION_VALIDATE = "validate"
# Implicit validation from a task outcome (engine/outcome.py): the briefing
# showed the memory, the work that followed went well. Deliberately a distinct
# verb from ``validate`` — ``memee audit --action validate_implicit`` is how an
# operator separates "somebody said this works" from "the loop inferred it".
ACTION_VALIDATE_IMPLICIT = "validate_implicit"
# Proven use (2026-11-14 adoption split). ``validate_implicit`` is the blanket
# outcome credit — "the briefing showed it and the task went well" — which says
# nothing about whether the agent actually used that memory. These two carry
# evidence that it did, and get their own verbs so ``memee adoption`` can tell
# the two apart without a schema column for "why":
#   * ``validate_cited`` — a ``[mem:…]`` citation confirmed, either from a
#     session transcript or by hand (``memee cite --confirm``). Until this
#     verb existed citations were logged as a plain ``validate``.
#   * ``usage_grounded`` — the transcript shows the memory was looked up
#     (``memory_get`` / ``get_briefing``) and then visibly referred back to
#     (engine/transcript.py). Until this verb existed it was logged as
#     ``validate_implicit``, indistinguishable from the blanket credit.
# Legacy rows keep their old verbs and are read the way they always meant:
# ``validate`` as explicit, ``validate_implicit`` as blanket credit.
ACTION_VALIDATE_CITED = "validate_cited"
ACTION_USAGE_GROUNDED = "usage_grounded"
# ``usage_judged`` — after the session ended, the session-LLM worker
# (engine/usage_judge.py) read the transcript and judged that the agent acted
# on a memory the session had been shown, backed by a verbatim quote that was
# checked against the transcript. Proven use, signed by the worker (never by
# the memory's own provenance), once per memory per session.
ACTION_USAGE_JUDGED = "usage_judged"
ACTION_INVALIDATE = "invalidate"
# Behavioural evidence (engine/behavioral.py): fractional α / β moves inferred
# from outcomes. Their own verbs, never ``validate`` / ``invalidate`` — so
# "somebody said this" and "the loop inferred this" stay separable in
# ``memee audit``, and outcome.py's once-per-session exclusion (which keys on
# ``USAGE_CREDIT_ACTIONS``) is not confused by them.
ACTION_VALIDATE_BEHAVIORAL = "validate_behavioral"
ACTION_INVALIDATE_BEHAVIORAL = "invalidate_behavioral"
# A session-level fact, not a memory event (``memory_id`` is NULL): this
# conversation ended in corroborated work (a non-fix commit landed / tests
# passed). engine/behavioral.py reads it so the SessionEnd transcript miner —
# which cannot see commits itself — can tell a corroborated session from a
# mere chat.
ACTION_SESSION_CORROBORATED = "session_corroborated"
# A session-level fact (``memory_id`` NULL): the usage judge has applied its
# verdicts for this conversation. The idempotence marker — re-draining the
# same session finds it and applies nothing twice.
ACTION_SESSION_JUDGED = "session_judged"
ACTION_PROMOTE = "promote"
# v2.4.21 (plan 4.4): a staged memory leaving the pen for the live
# knowledge base. Distinct from ``promote`` — that one is about maturity
# (hypothesis → canon), this one is about visibility.
ACTION_PROMOTE_STAGED = "promote_staged"
ACTION_DEPRECATE = "deprecate"
ACTION_RESTORE = "restore"
ACTION_DELETE = "delete"
# A memory's BODY was rewritten in place (not a new record): dedup-merge folds
# a near-duplicate in as a section, dream auto-split turns an oversized parent
# into an index. Carries before_hash + after_hash so `memee audit` proves the
# body changed and to what. Distinct from ``record`` (a new memory) — this is an
# edit to an existing one.
ACTION_EDIT = "edit"
ACTION_CONTEXT_WRITE = "context_write"
ACTION_CONTEXT_RESOLVE = "context_resolve"
# Context-store hygiene (2026-09-24 audit): a blob resolved not by a human
# but by the store itself — either write_context's write-time auto-supersede
# (a newer blob in the same thread landed) or `memee context prune`'s
# age-out pass. Distinct from ACTION_CONTEXT_RESOLVE so `memee audit` can
# tell "somebody closed this out" from "the store cleaned up after itself".
ACTION_CONTEXT_SUPERSEDE = "context_supersede"
ACTION_CONTEXT_AGE_OUT = "context_age_out"
# F2 personal layer: episodic memory + editable profile.
ACTION_EPISODE_RECORD = "episode_record"
ACTION_EPISODE_ARCHIVE = "episode_archive"
ACTION_PROFILE_SET = "profile_set"
ACTION_PROFILE_REMOVE = "profile_remove"
# v2.4.23: `memee recalibrate` reset a memory's confidence_score/alpha/beta
# back onto the Beta posterior (and, for zero-evidence rows whose prior had
# been corrupted by a non-posterior write, back to the honest source-type
# seed). Distinct from `validate`/`invalidate` — no evidence was observed,
# the books were just corrected.
ACTION_RECALIBRATE = "recalibrate"
# `memee scope label`: a memory got its project/general scope label.
ACTION_SCOPE_LABEL = "scope_label"
# `memee consolidate`: a rule was written from a cluster of variants (logged
# on the rule and on each member), and the undo that releases the members.
ACTION_CONSOLIDATE = "consolidate"
ACTION_CONSOLIDATE_UNDO = "consolidate_undo"
#: A newer decision replaced this one / was un-replaced (``engine/supersede``).
ACTION_SUPERSEDE = "supersede"
ACTION_SUPERSEDE_UNDO = "supersede_undo"

KNOWN_ACTIONS: frozenset[str] = frozenset({
    ACTION_RECORD,
    ACTION_VALIDATE,
    ACTION_VALIDATE_IMPLICIT,
    ACTION_VALIDATE_CITED,
    ACTION_USAGE_GROUNDED,
    ACTION_USAGE_JUDGED,
    ACTION_INVALIDATE,
    ACTION_VALIDATE_BEHAVIORAL,
    ACTION_INVALIDATE_BEHAVIORAL,
    ACTION_SESSION_CORROBORATED,
    ACTION_SESSION_JUDGED,
    ACTION_PROMOTE,
    ACTION_PROMOTE_STAGED,
    ACTION_DEPRECATE,
    ACTION_RESTORE,
    ACTION_DELETE,
    ACTION_EDIT,
    ACTION_CONTEXT_WRITE,
    ACTION_CONTEXT_RESOLVE,
    ACTION_CONTEXT_SUPERSEDE,
    ACTION_CONTEXT_AGE_OUT,
    ACTION_EPISODE_RECORD,
    ACTION_EPISODE_ARCHIVE,
    ACTION_PROFILE_SET,
    ACTION_PROFILE_REMOVE,
    ACTION_RECALIBRATE,
    ACTION_SCOPE_LABEL,
    ACTION_CONSOLIDATE,
    ACTION_CONSOLIDATE_UNDO,
    ACTION_SUPERSEDE,
    ACTION_SUPERSEDE_UNDO,
})

#: Every verb that means "this memory was credited as used". The read side of
#: every "already counted?" guard (outcome's once-per-session exclusion, the
#: transcript's usage-credit dedupe, interview's forget rule) asks for this
#: whole set, so splitting the verbs changed what ``memee adoption`` reports
#: and nothing about who gets credited how often.
USAGE_CREDIT_ACTIONS: tuple[str, ...] = (
    ACTION_VALIDATE,
    ACTION_VALIDATE_IMPLICIT,
    ACTION_VALIDATE_CITED,
    ACTION_USAGE_GROUNDED,
    ACTION_USAGE_JUDGED,
)
#: Evidence the memory was actually used: a citation, a grounded lookup, a
#: quote-verified judgement of the transcript, an explicit ``validate`` (see
#: :func:`is_import_actor` for the rows excluded).
PROVEN_USE_ACTIONS: tuple[str, ...] = (
    ACTION_VALIDATE,
    ACTION_VALIDATE_CITED,
    ACTION_USAGE_GROUNDED,
    ACTION_USAGE_JUDGED,
)
#: Blanket credit: shown in a briefing before work that went well.
BLANKET_CREDIT_ACTIONS: tuple[str, ...] = (ACTION_VALIDATE_IMPLICIT,)

# Usage and verdict verbs describe what somebody did WITH a memory, so the
# memory's own provenance (who wrote it) is never a stand-in for who used or
# judged it. Without this, a citation of an imported memory was signed
# ``import:chatgpt`` and carried the import's session id (``decompose:…``) —
# which also hid it from the once-per-session guards, since that "session"
# never matches a real conversation. With no explicit actor and no
# ``MEMEE_AGENT`` / session env, such a row is honestly ``unknown`` /
# unattributed instead.
_NO_PROVENANCE_ACTOR = frozenset({
    ACTION_VALIDATE,
    ACTION_INVALIDATE,
    ACTION_VALIDATE_CITED,
    ACTION_USAGE_GROUNDED,
    ACTION_USAGE_JUDGED,
})


def is_import_actor(actor_agent: str | None) -> bool:
    """``import:*`` actors never prove use.

    Legacy ``validate`` rows written before the usage verbs existed fell back
    to the memory's ``source_agent`` for their actor, so a citation of an
    imported memory shows up as ``validate`` by ``import:chatgpt`` — and nobody
    can tell it from a bulk import's own writes. Either way it is not an agent
    saying "this worked", so the adoption metric leaves it out entirely.
    """
    return str(actor_agent or "").strip().lower().startswith("import:")

# Column widths in storage/models.py.
_MAX_ACTOR = 255
_MAX_ACTION = 40

CLIENT_ENV = "MEMEE_CLIENT"


def content_hash(text: str | None) -> str | None:
    """sha256 hex digest of a memory body, or ``None`` for empty input."""
    if not text:
        return None
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _actor_agent(explicit: str, memory) -> str:
    """explicit → ``MEMEE_AGENT`` → the row's own source_agent → unknown."""
    from memee.provenance import current_agent

    for candidate in (
        explicit,
        current_agent(""),
        getattr(memory, "source_agent", "") or "",
    ):
        cleaned = str(candidate or "").strip()
        if cleaned:
            return cleaned[:_MAX_ACTOR]
    return "unknown"


def _actor_session(explicit: str, memory) -> str:
    from memee.provenance import current_session

    for candidate in (
        explicit,
        current_session(),
        getattr(memory, "source_session", "") or "",
    ):
        cleaned = str(candidate or "").strip()
        if cleaned:
            return cleaned[:_MAX_ACTOR]
    return ""


def log_event(
    session: Session,
    action: str,
    memory=None,
    *,
    memory_id: str = "",
    before_hash: str | None = None,
    after_hash: str | None = None,
    actor_agent: str = "",
    actor_session: str = "",
    client: str = "",
    commit: bool = False,
) -> AuditEvent | None:
    """Append one audit row to ``session``.

    ``memory`` fills in the id, the actor fallbacks, and — unless the
    caller says otherwise — the content hash: ``before_hash`` for a
    ``delete``, ``after_hash`` for everything else (see the module
    docstring's hash convention).

    The row is *added*, not committed, unless ``commit=True``: normally
    the caller's own commit carries it, so the audit row and the change
    it describes land in one transaction or neither does.

    Returns the row, or ``None`` when logging failed (never raises).
    """
    try:
        mem_id = (memory_id or getattr(memory, "id", "") or "") or None

        if memory is not None:
            body = getattr(memory, "content", None)
            if action == ACTION_DELETE:
                if before_hash is None:
                    before_hash = content_hash(body)
            elif after_hash is None:
                after_hash = content_hash(body)

        actor_src = None if action in _NO_PROVENANCE_ACTOR else memory
        event = AuditEvent(
            action=str(action)[:_MAX_ACTION],
            memory_id=mem_id,
            before_hash=before_hash,
            after_hash=after_hash,
            actor_agent=_actor_agent(actor_agent, actor_src),
            actor_session=_actor_session(actor_session, actor_src),
            client=(client or os.environ.get(CLIENT_ENV, "") or "").strip()[
                :_MAX_ACTOR
            ]
            or None,
        )
        session.add(event)
        if commit:
            session.commit()
        return event
    except Exception:
        # Metadata must never break a write. A failed rollback here would
        # be worse than the missing row, so we do not touch the session.
        return None


def memories_with_action(
    session: Session,
    actions: Iterable[str],
    *,
    actor_session: str | None = None,
    since=None,
    memory_ids: Iterable[str] | None = None,
) -> set[str]:
    """Memory ids that already carry one of ``actions`` in the given scope.

    The read half of the audit trail's "has this already been counted?"
    question — used by ``engine/outcome`` so a memory is credited at most
    once per conversation, whether the earlier credit was an explicit
    ``validate`` or an implicit one from the same loop.

    Scope with ``actor_session`` and/or ``since`` (a time window), and
    optionally narrow to ``memory_ids``. ``actor_session`` has three states:
    ``None`` (default) does not filter on the actor at all, a non-empty string
    matches that one conversation, and ``""`` matches the *unattributed* rows
    — the writes that happened in a process which knew no session id. Callers
    that know a session id ask for it and, separately, for the unattributed
    rows inside their window; a credit nobody signed is still a credit.

    Never raises: this guards a write path, and a failed audit read must not
    be the reason a hook explodes. On failure it returns the empty set —
    "nothing counted yet", the same answer a fresh database gives.
    """
    try:
        q = session.query(AuditEvent.memory_id).filter(
            AuditEvent.memory_id.isnot(None)
        )
        acts = [a for a in (actions or ()) if a]
        if not acts:
            return set()
        q = q.filter(AuditEvent.action.in_(acts))
        if actor_session is not None:
            if actor_session:
                q = q.filter(
                    AuditEvent.actor_session == actor_session[:_MAX_ACTOR]
                )
            else:
                q = q.filter(
                    (AuditEvent.actor_session.is_(None))
                    | (AuditEvent.actor_session == "")
                )
        if since is not None:
            q = q.filter(AuditEvent.ts >= since)
        if memory_ids is not None:
            ids = [i for i in memory_ids if i]
            if not ids:
                return set()
            q = q.filter(AuditEvent.memory_id.in_(ids))
        return {row[0] for row in q.all() if row[0]}
    except Exception:
        return set()


def recent_events(
    session: Session,
    *,
    since=None,
    memory_ids: Iterable[str] | None = None,
    action: str = "",
    limit: int = 50,
) -> list[AuditEvent]:
    """Newest-first audit rows, filtered the way ``memee audit`` filters.

    ``memory_ids`` is a set rather than a single id because the CLI
    resolves a short hash to a memory that may already be purged — in
    which case the tombstone is looked up by the id itself.
    """
    q = session.query(AuditEvent)
    if since is not None:
        q = q.filter(AuditEvent.ts >= since)
    if memory_ids is not None:
        ids = [i for i in memory_ids if i]
        # An explicit but empty id filter means "nothing matched" — honour
        # that instead of silently widening to every event.
        q = q.filter(AuditEvent.memory_id.in_(ids or ["\x00none"]))
    if action:
        q = q.filter(AuditEvent.action == action)
    return q.order_by(AuditEvent.ts.desc(), AuditEvent.id.desc()).limit(limit).all()
