"""The editable user profile — named facts about the user (F2).

Claude Memory lets a user keep editable "topics" that are always in scope —
who they are, how they like to work, what to call them. This module is Memee's
equivalent: a small, per-brain collection of named facts the user owns and
edits directly (``set_fact`` / ``get_profile`` / ``remove_fact``).

A profile fact is deliberately *not* a ``Memory``: it is keyed by a unique
``topic`` (set overwrites in place), it carries no confidence or maturity (it
is true because the user said so), and it always lives in the personal realm.
Identity documents and credentials are rejected at write time (the F1 hard
blocklist); ordinary PII — an email, a phone number — is a legitimate part of
a profile and is kept.

``pinned`` facts are the ones the user wants every agent to see. ``pinned_facts``
returns them and ``pinned_block`` renders the "About you" section the briefing
injects — the per-fact equivalent of opting the personal realm into sharing.
"""

from __future__ import annotations

import os
import re
from difflib import SequenceMatcher

from sqlalchemy import or_
from sqlalchemy.orm import Session

from memee.storage.models import (
    DEFAULT_BRAIN_ID,
    ProfileFact,
    current_brain_id,
    utcnow,
)

_MAX_TOPIC = 200
_MAX_SOURCE = 255

_HARD_BLOCK_MSG = (
    "hard_blocked: the content contains identity-document, "
    "criminal/immigration, or credential material that Memee never stores."
)

# Briefing "About you" block sizing. Kept small — the profile injects the
# few facts the user pinned, not a biography.
_PINNED_MAX_ENV = "MEMEE_PROFILE_MAX_FACTS"
_PINNED_MAX_DEFAULT = 8
_NO_PROFILE_ENV = "MEMEE_NO_PROFILE"
_TRUTHY = {"1", "true", "yes", "on"}


def _brain_clause(brain_id: str | None = None):
    """This fact belongs to ``brain_id`` (default brain also admits NULL)."""
    bid = brain_id or current_brain_id()
    if bid == DEFAULT_BRAIN_ID:
        return or_(ProfileFact.brain_id == bid, ProfileFact.brain_id.is_(None))
    return ProfileFact.brain_id == bid


def _normalize_topic(topic: str) -> str:
    return (topic or "").strip()[:_MAX_TOPIC]


# ── Near-duplicate content detection ────────────────────────────────────────
#
# ``set_fact`` upserts strictly by exact ``topic`` string. Nothing stops a
# caller (or the same caller on a later day, phrasing it slightly
# differently) from recording the same underlying fact under a new topic
# name — ``agent_cost_preference`` / ``subagent_cost_preference`` /
# ``coding_subagent_cost`` all say "prefer a cheaper model for delegated
# work", and ``local_ai_delegation`` / ``local_model_delegation`` are the
# same runbook written twice. A profile with three rows for one fact is
# worse than the duplicate-memory problem this mirrors: every one of them
# renders in ``pinned_block``/the persona's "Who they are", so a fresh agent
# sees the same instruction 2-3 times and it counts against the same tiny
# ``_PINNED_MAX_DEFAULT`` budget.
#
# Conservative by design (precision over recall): cosine via the configured
# embedding model when available, otherwise ``SequenceMatcher`` on
# normalised content — both thresholds are high enough that two genuinely
# different facts sharing a topic area ("local_ai_hardware" vs
# "local_ai_delegation" — hardware inventory vs a routing preference) do not
# collide.
_PROFILE_DEDUP_THRESHOLD_DEFAULT = 0.87
_PROFILE_DEDUP_FALLBACK_THRESHOLD_DEFAULT = 0.82


def _profile_dedup_threshold(env_var: str, default: float) -> float:
    raw = os.environ.get(env_var)
    if raw is None:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if 0.0 < val <= 1.0 else default


def _normalize_content(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def find_near_duplicate_fact(
    session: Session,
    content: str,
    *,
    exclude_topic: str | None = None,
    candidates: list[ProfileFact] | None = None,
) -> tuple[ProfileFact | None, float, str | None]:
    """The existing fact whose content is a near-duplicate of ``content``.

    Returns ``(fact_or_None, score, method)`` where ``method`` is
    ``"semantic"`` (embedding cosine) or ``"lexical"`` (SequenceMatcher
    fallback, used when the embedding model can't be loaded). ``candidates``
    lets a repair pass supply its own pool (e.g. to compare every fact
    pairwise); defaults to every fact in the active brain via
    :func:`get_profile`.
    """
    facts = candidates if candidates is not None else get_profile(session)
    exclude = _normalize_topic(exclude_topic or "")
    facts = [f for f in facts if (f.topic or "").strip() != exclude]
    content = (content or "").strip()
    if not facts or not content:
        return None, 0.0, None

    try:
        from memee.engine.embeddings import cosine_similarity, embed_document

        cand_vec = embed_document(content)
    except Exception:
        cand_vec = None

    if cand_vec:
        threshold = _profile_dedup_threshold(
            "MEMEE_PROFILE_DEDUP_THRESHOLD", _PROFILE_DEDUP_THRESHOLD_DEFAULT,
        )
        best, best_score = None, 0.0
        for f in facts:
            try:
                fv = embed_document(f.content or "")
            except Exception:
                fv = None
            if not fv:
                continue
            score = float(cosine_similarity(cand_vec, fv))
            if score > best_score:
                best_score, best = score, f
        if best is not None and best_score >= threshold:
            return best, best_score, "semantic"
        return None, 0.0, None

    # Safe fallback: no embedding model available. Lexical similarity on
    # normalised content — cruder (monolingual, wording-sensitive) but never
    # silently skipped, and still catches the exact-repeat case that started
    # this (identical Czech paragraph under three different topic names).
    threshold = _profile_dedup_threshold(
        "MEMEE_PROFILE_DEDUP_FALLBACK_THRESHOLD",
        _PROFILE_DEDUP_FALLBACK_THRESHOLD_DEFAULT,
    )
    norm_cand = _normalize_content(content)
    best, best_score = None, 0.0
    for f in facts:
        score = SequenceMatcher(None, norm_cand, _normalize_content(f.content or "")).ratio()
        if score > best_score:
            best_score, best = score, f
    if best is not None and best_score >= threshold:
        return best, best_score, "lexical"
    return None, 0.0, None


def set_fact(
    session: Session,
    topic: str,
    content: str,
    *,
    pinned: bool | None = None,
    source: str = "",
    project: str | None = None,
    commit: bool = True,
) -> ProfileFact:
    """Create or update a profile fact, keyed by ``topic`` (upsert in place).

    Rejects hard-blocklisted content (identity documents, credentials).
    ``pinned=None`` on an update leaves the existing pin state untouched; on a
    create it defaults to unpinned. Returns the stored fact.

    ``project`` names the project the fact is about; ``""`` means it holds
    everywhere. ``None`` (not said) keeps an existing fact's scope and, for a
    new one, scopes it to a registered project its topic names.
    """
    from memee.provenance import current_agent
    from memee.storage.audit import ACTION_PROFILE_SET, log_event
    from memee.storage.realms import is_hard_blocked

    topic = _normalize_topic(topic)
    if not topic:
        raise ValueError("profile fact needs a topic")
    content = (content or "").strip()
    if not content:
        raise ValueError("profile fact needs content")
    if is_hard_blocked(f"{topic}\n{content}"):
        raise ValueError(_HARD_BLOCK_MSG)

    # F4: a profile fact is "who I am" — inherently personal data. On a Pro brain
    # with the personal realm disabled org-wide it must be refused, like every
    # Memory and (now) episode write; otherwise a company brain that opted out of
    # personal data still held the employee's profile.
    from types import SimpleNamespace

    from memee import plugins

    allowed, reason = plugins.check_write_allowed(
        SimpleNamespace(realm="personal"), session
    )
    if not allowed:
        raise ValueError(reason or "the personal realm is disabled by policy")

    src = (source or current_agent("")).strip()[:_MAX_SOURCE] or None

    fact = (
        session.query(ProfileFact)
        .filter(_brain_clause(), ProfileFact.topic == topic)
        .first()
    )
    deduped_from: str | None = None
    dedup_method: str | None = None
    dedup_score = 0.0
    if fact is None:
        # New topic — before creating a new row, check whether this is the
        # same underlying fact as an existing one under a different name
        # (see ``find_near_duplicate_fact``). If so, update THAT fact in
        # place instead of growing the profile with a near-twin the router/
        # persona would then render twice.
        dup, dedup_score, dedup_method = find_near_duplicate_fact(session, content)
        if dup is not None and project and not fact_applies_to(dup, project):
            dup, dedup_score, dedup_method = None, 0.0, None
        if dup is not None:
            fact = dup
            deduped_from = topic

    if fact is None:
        fact = ProfileFact(
            brain_id=current_brain_id(),
            topic=topic,
            content=content,
            pinned=bool(pinned) if pinned is not None else False,
            source=src,
            project=(
                infer_fact_project(session, topic) if project is None
                else _normalize_topic(project) or None
            ),
        )
        session.add(fact)
    else:
        fact.content = content
        if pinned is not None:
            fact.pinned = bool(pinned)
        if src:
            fact.source = src
        if project is not None:
            fact.project = _normalize_topic(project) or None
        fact.updated_at = utcnow()
    session.flush()

    log_event(session, ACTION_PROFILE_SET, actor_agent=src or "")

    if commit:
        session.commit()

    # Transient (non-persisted) hint for callers that want to tell the user
    # what happened — not a column, so it never round-trips through a fresh
    # query. Set only when this write deduped into an existing topic.
    fact._memee_deduped_from_topic = deduped_from
    fact._memee_dedup_method = dedup_method
    fact._memee_dedup_score = dedup_score
    return fact


def get_profile(session: Session) -> list[ProfileFact]:
    """Every profile fact for the active brain, pinned first then most-recent."""
    return (
        session.query(ProfileFact)
        .filter(_brain_clause())
        .order_by(ProfileFact.pinned.desc(), ProfileFact.updated_at.desc())
        .all()
    )


def infer_fact_project(session: Session, topic: str) -> str | None:
    """The registered project a topic names (``orbita_voice`` → ``Orbita``)."""
    from memee.storage.models import Project
    from memee.storage.projects import _ident

    words = [w for w in re.split(r"[\W_]+", (topic or "").lower()) if w]
    grams = {
        "".join(words[i:j])
        for i in range(len(words)) for j in range(i + 1, min(len(words), i + 3) + 1)
    }
    names = [n for (n,) in session.query(Project.name) if n and len(_ident(n)) >= 4]
    hits = [n for n in names if _ident(n) in grams]
    return max(hits, key=lambda n: len(_ident(n))) if hits else None


def fact_applies_to(fact: ProfileFact, project: str | None) -> bool:
    """True for a general fact, and for one about ``project`` (name or path)."""
    from pathlib import PurePath

    from memee.storage.projects import same_family

    if not fact.project:
        return True
    if not project:
        return False
    return same_family(fact.project, project) or same_family(
        fact.project, PurePath(project).name
    )


def general_facts(session: Session) -> list[ProfileFact]:
    """Facts about the user that hold in every project."""
    return [f for f in get_profile(session) if not f.project]


def project_facts(session: Session, project: str | None) -> list[ProfileFact]:
    """Facts scoped to ``project`` (name or path), most-recent first."""
    if not project:
        return []
    return [
        f for f in get_profile(session) if f.project and fact_applies_to(f, project)
    ]


def project_block(session: Session, project: str | None, *, max_facts: int = 12) -> str:
    """"What the user wants here" for one project's briefing (or "")."""
    if (os.environ.get(_NO_PROFILE_ENV) or "").strip().lower() in _TRUTHY:
        return ""
    from types import SimpleNamespace

    from memee import plugins

    allowed, _ = plugins.check_write_allowed(SimpleNamespace(realm="personal"), session)
    facts = project_facts(session, project) if allowed else []
    if not facts:
        return ""
    lines = [f"What the user wants in {facts[0].project}:"]
    for fact in facts[:max_facts]:
        content = (fact.content or "").strip().replace("\n", " ")
        if len(content) > 240:
            content = content[:237].rstrip() + "…"
        lines.append(f"→ {fact.topic}: {content}")
    return "\n".join(lines)


def get_fact(session: Session, topic: str) -> ProfileFact | None:
    """One profile fact by topic, or ``None``."""
    topic = _normalize_topic(topic)
    if not topic:
        return None
    return (
        session.query(ProfileFact)
        .filter(_brain_clause(), ProfileFact.topic == topic)
        .first()
    )


def remove_fact(session: Session, topic: str, *, commit: bool = True) -> bool:
    """Delete a profile fact by topic. Returns True if one was removed."""
    from memee.storage.audit import ACTION_PROFILE_REMOVE, log_event

    fact = get_fact(session, topic)
    if fact is None:
        return False
    session.delete(fact)
    session.flush()
    log_event(session, ACTION_PROFILE_REMOVE)
    if commit:
        session.commit()
    return True


def pinned_facts(session: Session) -> list[ProfileFact]:
    """The pinned facts for the active brain, most-recent first.

    This is the export the briefing consumes: the router (or the ``get_briefing``
    MCP tool) renders these into an "About you" block so the facts the user
    pinned reach every agent, regardless of task relevance.
    """
    return (
        session.query(ProfileFact)
        .filter(_brain_clause(), ProfileFact.pinned.is_(True))
        .order_by(ProfileFact.updated_at.desc())
        .all()
    )


def _pinned_max() -> int:
    try:
        return max(1, int(os.environ.get(_PINNED_MAX_ENV, str(_PINNED_MAX_DEFAULT))))
    except ValueError:
        return _PINNED_MAX_DEFAULT


def pinned_block(
    session: Session, *, max_facts: int | None = None, project: str | None = None,
) -> str:
    """Render the "About you" briefing block from pinned facts (or "").

    Returns an empty string when nothing is pinned or the surface is silenced
    (``MEMEE_NO_PROFILE=1``). The block is intentionally tiny — a header plus
    one ``→ topic: content`` bullet per pinned fact, capped at ``max_facts``.
    """
    if (os.environ.get(_NO_PROFILE_ENV) or "").strip().lower() in _TRUTHY:
        return ""
    # F4: profile facts are personal. On a Pro brain with the personal realm
    # disabled org-wide, they must not be rendered into the shared briefing —
    # otherwise the employee's pinned personal facts reached every agent on a
    # brain that opted out of holding personal data.
    from memee import plugins
    from types import SimpleNamespace

    allowed, _ = plugins.check_write_allowed(
        SimpleNamespace(realm="personal"), session
    )
    if not allowed:
        return ""
    facts = [f for f in pinned_facts(session) if fact_applies_to(f, project)]
    if not facts:
        return ""
    cap = max_facts if max_facts is not None else _pinned_max()
    lines = ["About you:"]
    for fact in facts[:cap]:
        content = (fact.content or "").strip().replace("\n", " ")
        if len(content) > 200:
            content = content[:197].rstrip() + "…"
        lines.append(f"→ {fact.topic}: {content}")
    return "\n".join(lines)


def describe(fact: ProfileFact) -> dict:
    """JSON-serializable view of one profile fact."""
    return {
        "id": fact.id,
        "topic": fact.topic,
        "content": fact.content,
        "pinned": bool(fact.pinned),
        "source": fact.source or "",
        "project": fact.project or "",
        "created_at": fact.created_at.isoformat() if fact.created_at else None,
        "updated_at": fact.updated_at.isoformat() if fact.updated_at else None,
    }


# ── Repair: consolidate EXISTING duplicate facts ────────────────────────────
#
# ``find_near_duplicate_fact`` (above) stops new duplicates at write time.
# It does nothing for topics that were already split before this fix shipped
# — a live profile can hold ``agent_cost_preference`` /
# ``subagent_cost_preference`` / ``coding_subagent_cost`` (three topics, one
# fact) and ``local_ai_delegation`` / ``local_model_delegation`` (two topics,
# one fact) side by side. This pass finds and, on request, consolidates them.


def _pair_similarity(a: str, b: str) -> tuple[float | None, str | None]:
    """Similarity between two content strings — ``(score, method)`` or
    ``(None, None)`` when either is empty. Mirrors
    :func:`find_near_duplicate_fact`'s two-tier strategy for exactly one
    pair, used by the all-pairs audit below."""
    a, b = (a or "").strip(), (b or "").strip()
    if not a or not b:
        return None, None
    try:
        from memee.engine.embeddings import cosine_similarity, embed_document

        va, vb = embed_document(a), embed_document(b)
    except Exception:
        va = vb = None
    if va and vb:
        return float(cosine_similarity(va, vb)), "semantic"
    return (
        SequenceMatcher(None, _normalize_content(a), _normalize_content(b)).ratio(),
        "lexical",
    )


def audit_duplicate_facts(session: Session) -> list[dict]:
    """Every near-duplicate pair among the active brain's profile facts.

    Read-only — reports what :func:`dedupe_profile_facts` would do without
    touching the database. All-pairs (profiles are small: tens of facts, not
    thousands), sorted best-match first; each fact is claimed by at most one
    merge so a chain of three near-identical topics collapses onto a single
    canonical one instead of forming overlapping pairs. The older fact
    (earlier ``created_at``) is always the keeper — it is the one every
    other agent has already seen and cited.
    """
    facts = get_profile(session)
    scored: list[tuple[float, str, ProfileFact, ProfileFact]] = []
    for i in range(len(facts)):
        for j in range(i + 1, len(facts)):
            f1, f2 = facts[i], facts[j]
            if (f1.project or "") != (f2.project or ""):
                continue
            score, method = _pair_similarity(f1.content, f2.content)
            if score is None or method is None:
                continue
            threshold = (
                _PROFILE_DEDUP_THRESHOLD_DEFAULT if method == "semantic"
                else _PROFILE_DEDUP_FALLBACK_THRESHOLD_DEFAULT
            )
            if score >= threshold:
                scored.append((score, method, f1, f2))
    scored.sort(key=lambda t: -t[0])

    claimed: set[str] = set()
    findings: list[dict] = []
    for score, method, f1, f2 in scored:
        if f1.id in claimed or f2.id in claimed:
            continue
        older, newer = (
            (f1, f2) if (f1.created_at or utcnow()) <= (f2.created_at or utcnow())
            else (f2, f1)
        )
        claimed.add(newer.id)
        findings.append({
            "keep_id": older.id,
            "keep_topic": older.topic,
            "drop_id": newer.id,
            "drop_topic": newer.topic,
            "score": round(score, 4),
            "method": method,
        })
    return findings


def dedupe_profile_facts(
    session: Session, *, dry_run: bool = True, commit: bool = True
) -> dict:
    """Consolidate existing duplicate profile facts. Dry-run by default.

    For each pair :func:`audit_duplicate_facts` finds, the newer topic is
    removed; if it was pinned, the surviving (older) fact is pinned too, so
    consolidation never silently drops a fact out of the briefing's "About
    you" block. Every removal is audit-logged exactly like
    :func:`remove_fact`. Returns
    ``{"found", "merged", "dry_run", "pairs"}``.
    """
    from memee.storage.audit import ACTION_PROFILE_REMOVE, log_event

    findings = audit_duplicate_facts(session)
    stats = {
        "found": len(findings),
        "merged": 0,
        "dry_run": dry_run,
        "pairs": findings,
    }
    if dry_run or not findings:
        return stats

    by_id = {f.id: f for f in get_profile(session)}
    for item in findings:
        keep = by_id.get(item["keep_id"])
        drop = by_id.get(item["drop_id"])
        if keep is None or drop is None:
            continue
        if drop.pinned and not keep.pinned:
            keep.pinned = True
        session.delete(drop)
        session.flush()
        log_event(session, ACTION_PROFILE_REMOVE, actor_agent="memee-dedupe")
        stats["merged"] += 1

    if commit:
        session.commit()
    else:
        session.flush()
    return stats
