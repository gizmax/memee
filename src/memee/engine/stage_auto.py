"""Staging auto-promotion, and the junk filter that keeps the pen clean.

The staging pen (``storage/staging.py``) is where the session-LLM worker and
the regex transcript miner park what they extracted. Nothing in there reaches
an agent until somebody commits it — and on the live brain nobody did: 398
rows sat there for a month, zero ``promote_staged`` events, so every lesson the
worker paid a GPU for was wasted.

This module is the missing reviewer. It applies one conservative, explainable
policy to every staged row (``memee stage auto``, and a nightly dream pass):

  promote   when the row has waited ``MEMEE_STAGE_AUTO_DAYS`` (default 7),
            scores ≥ ``MEMEE_STAGE_AUTO_MIN_QUALITY`` (default 4.0), carries no
            contradiction flag, sits in a shareable realm at no more than the
            default sensitivity, and survives the junk filter. It enters
            circulation as a *hypothesis* (maturity is untouched: it still has
            to earn ``tested`` from real use), audit action ``promote_staged``
            with actor ``auto-promote``; the reason is stamped in its
            ``evidence_chain``.
  merge     when it is a lexical/semantic duplicate of a memory already in
            circulation: the body is folded into that memory through the
            ordinary dedup-merge and the staged copy is deleted (audit
            tombstone) rather than promoted twice.
  hold      otherwise: it stays in the pen (too new, low quality, conflicted,
            elevated sensitivity, personal realm).
  drop      only with ``drop_stale`` (CLI ``--drop-stale`` / env
            ``MEMEE_STAGE_AUTO_DROP_STALE=1`` in dream): junk, or older than
            ``MEMEE_STAGE_AUTO_STALE_DAYS`` (default 60) without ever
            qualifying. Hard-deleted with an audit tombstone, like
            ``memee stage drop``.

Kill switch: ``MEMEE_STAGE_AUTO=0`` disables the dream pass (the CLI still
works when asked for explicitly).

The junk filter (:func:`junk_reason`) is shared with the transcript miner and
``memee stage purge-junk``. It is language-agnostic by construction: it never
looks for chat words in any particular language, only for *shape* — a
verbatim chat utterance with no stated reason, a question, a stub.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from difflib import SequenceMatcher

from sqlalchemy.orm import Session

AUTO_ACTOR = "auto-promote"

#: Header the regex correction miner (``engine.transcript``) puts in front of
#: the quoted user turn. Its presence is the provenance signature of a raw
#: chat utterance wearing a lesson's clothes.
CORRECTION_PREFIX = "Correction raised during the session:"
_CORRECTION_SPLIT = "What the agent did in response:"

#: A quoted user turn longer than this is treated as having enough substance
#: to be judged by its reasoning rather than its mere shape.
RAW_UTTERANCE_MAX_CHARS = 400

# A stated reason. Closed, multilingual list of connectives that introduce a
# WHY; deliberately conservative (long, unambiguous words) so "if" / "when" /
# "ne" never count as a rationale. A chat message that explains itself is a
# candidate rule; one that merely complains is not.
_RATIONALE_RE = re.compile(
    r"\b(?:because|otherwise|so that|in order to|which is why|that is why|"
    r"due to|as a result|"
    r"protože|jelikož|proto(?:že)?|jinak|aby(?:ch|chom|ste)?|kvůli|"
    r"weil|damit|sonst|deshalb|"
    r"parce que|afin de|car|porque|para que|perché|affinché|ponieważ|żeby|"
    r"потому что|чтобы)\b",
    re.IGNORECASE,
)

_URL_ONLY_RE = re.compile(r"^\W*(?:https?://|www\.)\S+\W*$", re.IGNORECASE)


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text or "", flags=re.UNICODE)


def quoted_utterance(content: str) -> str | None:
    """The user turn quoted by the correction miner, or ``None`` if ``content``
    is not in that shape."""
    body = (content or "").lstrip()
    if not body.startswith(CORRECTION_PREFIX):
        return None
    quoted = body[len(CORRECTION_PREFIX):]
    quoted = quoted.split(_CORRECTION_SPLIT, 1)[0]
    return quoted.strip()


# A stated reason without a connective: a spaced dash or a semicolon followed
# by a real clause ("never call X without a timeout — the worker hangs").
_CLAUSE_BREAK_RE = re.compile(r"(?:\s[—–-]\s+|;\s*)\S+(?:\s+\S+){2,}")


def has_rationale(text: str) -> bool:
    return bool(_RATIONALE_RE.search(text or "") or _CLAUSE_BREAK_RE.search(text or ""))


def junk_reason(
    title: str, content: str, memory_type: str = "", *, strict: bool = False,
) -> str | None:
    """Why ``title``/``content`` is not a lesson worth keeping, else ``None``.

    Rules, all shape-based:

    * ``raw-utterance`` — the content is the correction miner's quote of a
      user turn (or is simply the title restated) and that turn gives no
      reason: a chat message, not a rule.
    * ``question`` — the title is a question; a lesson states, it does not ask.
    * ``url-title`` — the title is just a link.
    * ``stub`` — a title of three words or fewer over a body of twelve words
      or fewer: nothing to act on.
    """
    title = (title or "").strip()
    content = (content or "").strip()

    quoted = quoted_utterance(content)
    if quoted is not None:
        # A quoted turn that asks something is a question put to the agent,
        # whatever else it says; a short one with no stated reason is a chat
        # instruction. Neither is a rule.
        if "?" in quoted or "？" in quoted:
            return "raw-utterance"
        # A short quoted turn with no stated reason is a complaint or a chat
        # instruction, not a rule — unless the miner saw an explicit
        # prohibition in it ("never X, use Y"), which is a rule even when
        # terse, so it survives (as a staged draft) unless ``strict``. The
        # one-off cleanup of already-minted rows is strict: whatever the
        # miner called it, a raw utterance with no reason is not canon.
        terse_prohibition = memory_type == "anti_pattern" and not strict
        if (
            len(quoted) <= RAW_UTTERANCE_MAX_CHARS
            and not has_rationale(quoted)
            and not terse_prohibition
        ):
            return "raw-utterance"
    else:
        # Body is the title restated (optionally behind the same header).
        flat_t = " ".join(title.lower().split())
        flat_c = " ".join(content.lower().split())
        if flat_t and flat_c and (flat_c == flat_t or flat_c.rstrip(" .") == flat_t.rstrip(" .")):
            return "raw-utterance"

    if title.endswith(("?", "？", "¿")) or title.startswith("¿"):
        return "question"
    if _URL_ONLY_RE.match(title):
        return "url-title"
    if len(_words(title)) <= 3 and len(_words(content)) <= 12:
        return "stub"
    return None


# ── Configuration ────────────────────────────────────────────────────────


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def auto_enabled() -> bool:
    """Kill switch for the dream pass (``MEMEE_STAGE_AUTO=0`` turns it off)."""
    return _env_flag("MEMEE_STAGE_AUTO", True)


def auto_days() -> float:
    return _env_float("MEMEE_STAGE_AUTO_DAYS", 7.0)


def auto_min_quality() -> float:
    return _env_float("MEMEE_STAGE_AUTO_MIN_QUALITY", 4.0)


def stale_days() -> float:
    return _env_float("MEMEE_STAGE_AUTO_STALE_DAYS", 60.0)


def drop_stale_default() -> bool:
    return _env_flag("MEMEE_STAGE_AUTO_DROP_STALE", False)


# ── Backlog visibility ───────────────────────────────────────────────────


def staged_backlog(session: Session) -> dict:
    """``{"count": N, "oldest": datetime|None}`` for the active brain's pen."""
    from sqlalchemy import func

    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.staging import staged_memories

    count, oldest = (
        active_brain(staged_memories(
            session.query(func.count(Memory.id), func.min(Memory.created_at))
        )).one()
    )
    return {"count": int(count or 0), "oldest": oldest}


# ── Duplicate of something already in circulation ────────────────────────


def find_active_duplicate(session: Session, memory):
    """``(existing, similarity, method)`` when ``memory`` (staged) restates a
    memory that is already in circulation, else ``(None, 0.0, "")``.

    Lexical first (same fingerprint, or fuzzy normalised title + tag overlap —
    the quality gate's own test), then embedding cosine when both sides carry a
    vector. Never embeds on its own: a cold model load has no business in a
    housekeeping pass. Staged rows get their vectors from dream's
    ``_backfill_embeddings(session, staged=True)`` (phase 7b), which runs
    right before the dream's ``auto_stage``; a bare ``memee stage auto`` sees only the vectors already
    there (the circulating-row backfill never embeds a staged row), so its
    semantic branch only fires for rows the dream has embedded.
    """
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory, MaturityLevel
    from memee.storage.staging import active_memories

    pool = (
        active_brain(active_memories(session.query(Memory)))
        .filter(
            Memory.id != memory.id,
            Memory.type == memory.type,
            Memory.maturity != MaturityLevel.DEPRECATED.value,
            # A note folded into a colleague's copy is gone at its next version.
            (Memory.scope.is_(None)) | (Memory.scope != "team"),
        )
        .order_by(Memory.created_at.desc())
        .limit(2000)
        .all()
    )
    return best_duplicate(memory, pool)


def best_duplicate(memory, pool):
    """``(other, similarity, method)`` for the member of ``pool`` that
    ``memory`` restates, else ``(None, 0.0, "")``. Same tests as
    :func:`find_active_duplicate`; the caller decides what the pool is."""
    from memee.engine.quality_gate import (
        DEDUP_THRESHOLDS,
        _fingerprint,
        _normalize_title,
        _raw_title_key,
        _semantic_write_dedup_threshold,
    )

    pool = [o for o in pool if o.id != memory.id and o.type == memory.type]
    if not pool:
        return None, 0.0, ""

    threshold = DEDUP_THRESHOLDS["personal"]
    fp = _fingerprint(memory.type, memory.title or "", memory.tags)
    norm = _normalize_title(memory.title or "")
    raw_key = _raw_title_key(memory.title or "")
    tags = {t.lower() for t in (memory.tags or [])}

    best, best_score = None, 0.0
    for other in pool:
        if norm and _fingerprint(other.type, other.title or "", other.tags) == fp:
            return other, 1.0, "lexical"
        if raw_key and _raw_title_key(other.title or "") == raw_key:
            return other, 1.0, "lexical"
        other_tags = {t.lower() for t in (other.tags or [])}
        if not tags or not other_tags or not norm:
            continue
        overlap = len(tags & other_tags) / len(tags | other_tags)
        if overlap < 0.5:
            continue
        other_norm = _normalize_title(other.title or "")
        if not other_norm:
            continue
        score = SequenceMatcher(None, norm, other_norm).ratio() * 0.7 + overlap * 0.3
        if score > best_score:
            best, best_score = other, score
    if best is not None and best_score >= threshold:
        return best, best_score, "lexical"

    vec = memory.embedding
    if vec:
        from memee.engine.embeddings import cosine_similarity

        sem_threshold = _semantic_write_dedup_threshold()
        sem_best, sem_score = None, 0.0
        for other in pool:
            if not other.embedding:
                continue
            try:
                sim = cosine_similarity(vec, other.embedding)
            except Exception:
                continue
            if sim > sem_score:
                sem_best, sem_score = other, sim
        if sem_best is not None and sem_score >= sem_threshold:
            return sem_best, sem_score, "semantic"
    return None, 0.0, ""


# ── The policy ───────────────────────────────────────────────────────────


def _age_days(moment, now: datetime) -> float:
    if moment is None:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (now - moment).total_seconds()) / 86400.0


def _eligibility_blocker(session: Session, memory, policy: dict) -> str | None:
    """Why this row may not enter circulation unattended, else ``None``."""
    from memee.storage.realms import (
        Realm,
        Sensitivity,
        is_hard_blocked,
        realm_allowed,
        sensitivity_rank,
    )

    realm = (getattr(memory, "realm", None) or Realm.PROFESSIONAL.value)
    if realm == Realm.PERSONAL.value:
        return "personal-realm"
    if not realm_allowed(policy, realm):
        return "realm-not-allowed"
    if sensitivity_rank(getattr(memory, "sensitivity", None)) > sensitivity_rank(
        Sensitivity.INTERNAL.value
    ):
        return "elevated-sensitivity"
    if is_hard_blocked(f"{memory.title}\n{memory.content}"):
        return "hard-blocked"
    return None


#: Hold reasons that time alone never clears: such a row leaves the pen only
#: through a human (``memee stage review`` / ``commit`` / ``drop``) or
#: ``--drop-stale``. ``auto_stage`` counts them as ``needs_human``.
NEEDS_HUMAN_BLOCKERS = frozenset({
    "conflict", "personal-realm", "realm-not-allowed",
    "elevated-sensitivity", "hard-blocked",
})


def _promote(session: Session, memory, reason: str) -> None:
    from memee.storage.audit import ACTION_PROMOTE_STAGED, log_event
    from memee.storage.revisions import (
        CHANGE_STAGE_COMMIT,
        record_revision,
        revision_context,
    )
    from memee.storage.staging import STATUS_ACTIVE

    with revision_context(CHANGE_STAGE_COMMIT):
        memory.status = STATUS_ACTIVE
        chain = list(memory.evidence_chain or [])
        chain.append({
            "type": "auto_promote",
            "actor": AUTO_ACTOR,
            "reason": reason,
            "ts": datetime.now(timezone.utc).isoformat(),
        })
        memory.evidence_chain = chain
        record_revision(session, memory, CHANGE_STAGE_COMMIT)
        log_event(session, ACTION_PROMOTE_STAGED, memory, actor_agent=AUTO_ACTOR)


def _delete_staged(session: Session, memory) -> None:
    """Hard-delete a staged draft with an audit tombstone (``stage drop``)."""
    from memee.engine.lifecycle import purge_memory
    from memee.storage.audit import ACTION_DELETE, content_hash, log_event

    log_event(
        session, ACTION_DELETE,
        memory_id=memory.id,
        before_hash=content_hash(memory.content),
        actor_agent=AUTO_ACTOR,
    )
    purge_memory(session, memory)


def auto_stage(
    session: Session,
    *,
    apply: bool = False,
    drop_stale: bool = False,
    min_days: float | None = None,
    min_quality: float | None = None,
    stale_after_days: float | None = None,
    now: datetime | None = None,
    limit: int | None = None,
) -> dict:
    """Apply the auto-promotion policy to the active brain's staged rows.

    ``apply=False`` (default) decides and reports without changing anything.
    Returns ``{"dry_run", "scanned", "promoted", "merged", "held", "dropped",
    "details": [{"id", "title", "decision", "reason", ...}]}``; ``decision`` is
    one of ``promote`` / ``merge`` / ``hold`` / ``drop`` (what was done when
    applied, what *would* be done otherwise).
    """
    from memee.engine.citations import short_hash
    from memee.engine.quality_gate import merge_duplicate
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.realms import current_brain_policy
    from memee.storage.staging import staged_memories

    now = now or datetime.now(timezone.utc)
    min_days = auto_days() if min_days is None else min_days
    min_quality = auto_min_quality() if min_quality is None else min_quality
    stale_after = stale_days() if stale_after_days is None else stale_after_days

    q = active_brain(staged_memories(session.query(Memory))).order_by(
        Memory.created_at.asc()
    )
    if limit:
        q = q.limit(limit)
    rows = q.all()
    policy = current_brain_policy(session)

    report: dict = {
        "dry_run": not apply, "scanned": len(rows),
        "promoted": 0, "merged": 0, "held": 0, "dropped": 0,
        "merged_in_pen": 0, "needs_human": 0, "details": [],
    }

    def note(m, decision: str, reason: str, **extra) -> None:
        report["details"].append({
            "id": m.id, "hash": short_hash(m.id), "title": m.title,
            "decision": decision, "reason": reason, **extra,
        })

    # In-pen dedup: the same lesson extracted from several sessions would
    # otherwise wait out its days and enter circulation once per copy. Each
    # cluster of duplicates *inside* the pen keeps one row — the highest
    # quality, then the oldest — and folds the rest into it before the
    # policy runs, so the keeper carries the merged body into whatever it
    # becomes (promoted, merged into an active memory, held). Only rows that
    # could ever leave unattended take part (no junk, no conflict, no realm /
    # sensitivity / hard-block blocker), and only within one realm, so a
    # merge never moves content across a privacy boundary.
    def _pen_candidate(m) -> bool:
        return (
            not junk_reason(m.title, m.content, m.type)
            and not m.has_conflict
            and _eligibility_blocker(session, m, policy) is None
        )

    ranked = sorted(
        (m for m in rows if _pen_candidate(m)),
        key=lambda m: (
            -(float(m.quality_score) if m.quality_score is not None else 0.0),
            -_age_days(m.created_at, now),
            m.id,
        ),
    )
    keepers: list = []
    pen_dupes: dict = {}
    for m in ranked:
        same_realm = [k for k in keepers if (k.realm or "") == (m.realm or "")]
        other, sim, method = best_duplicate(m, same_realm)
        if other is not None:
            pen_dupes[m.id] = (other, sim, method)
        else:
            keepers.append(m)
    for m in rows:
        if m.id not in pen_dupes:
            continue
        keeper, sim, method = pen_dupes[m.id]
        if apply:
            merge_duplicate(
                session, keeper, m.content or "", list(m.tags or []),
                new_title=m.title, similarity=sim, commit=False,
            )
            _delete_staged(session, m)
        report["merged"] += 1
        report["merged_in_pen"] += 1
        note(m, "merge", f"duplicate-staged-{method}",
             into=short_hash(keeper.id), similarity=round(sim, 3))

    for m in rows:
        if m.id in pen_dupes:
            continue
        age = _age_days(m.created_at, now)
        quality = float(m.quality_score) if m.quality_score is not None else 0.0

        junk = junk_reason(m.title, m.content, m.type)
        if junk:
            if drop_stale:
                if apply:
                    _delete_staged(session, m)
                report["dropped"] += 1
                note(m, "drop", f"junk:{junk}")
            else:
                report["held"] += 1
                note(m, "hold", f"junk:{junk}")
            continue

        blocker = None
        if age < min_days:
            blocker = f"too-new ({age:.1f}d < {min_days:g}d)"
        elif quality < min_quality:
            blocker = f"low-quality ({quality:.1f} < {min_quality:g})"
        elif m.has_conflict:
            blocker = "conflict"
        else:
            blocker = _eligibility_blocker(session, m, policy)

        if blocker is None:
            existing, sim, method = find_active_duplicate(session, m)
            if existing is not None:
                if apply:
                    merge_duplicate(
                        session, existing, m.content or "", list(m.tags or []),
                        new_title=m.title, similarity=sim, commit=False,
                    )
                    _delete_staged(session, m)
                report["merged"] += 1
                note(m, "merge", f"duplicate-{method}",
                     into=short_hash(existing.id), similarity=round(sim, 3))
                continue
            reason = (
                f"age {age:.0f}d >= {min_days:g}d, quality {quality:.1f} >= "
                f"{min_quality:g}, no conflict, not a duplicate"
            )
            if apply:
                _promote(session, m, reason)
            report["promoted"] += 1
            note(m, "promote", reason)
            continue

        if drop_stale and age >= stale_after:
            if apply:
                _delete_staged(session, m)
            report["dropped"] += 1
            note(m, "drop", f"stale ({age:.0f}d >= {stale_after:g}d): {blocker}")
        else:
            report["held"] += 1
            if blocker in NEEDS_HUMAN_BLOCKERS:
                report["needs_human"] += 1
            note(m, "hold", blocker)

    if apply:
        session.commit()
    return report


def format_auto_report(report: dict, *, verbose: bool = False) -> str:
    head = "[DRY RUN] " if report.get("dry_run") else ""
    line = (
        f"{head}staging auto: {report.get('scanned', 0)} scanned, "
        f"{report.get('promoted', 0)} promoted, {report.get('merged', 0)} merged "
        f"into existing, {report.get('dropped', 0)} dropped, "
        f"{report.get('held', 0)} held"
    )
    if report.get("merged_in_pen"):
        line += f" ({report['merged_in_pen']} merged were duplicates inside the pen)"
    if report.get("needs_human"):
        line += (
            f"; {report['needs_human']} waiting for a human "
            f"(personal / sensitive / conflicted: memee stage review)"
        )
    if not verbose:
        return line
    out = [line]
    for d in report.get("details", []):
        out.append(f"  {d['decision']:<7} [mem:{d['hash']}] {d['title'][:80]}  ({d['reason']})")
    return "\n".join(out)


# ── Purging junk already in circulation ──────────────────────────────────


def purge_junk(
    session: Session,
    *,
    apply: bool = False,
    purge: bool = False,
    reason: str = "junk: raw user utterance minted by the regex correction miner",
) -> dict:
    """Retire live memories that are a verbatim chat message in lesson form.

    Scope is deliberately narrow: only rows carrying the correction miner's
    signature (:data:`CORRECTION_PREFIX`) are examined, so nothing a human
    recorded, no LLM-extracted lesson and no marker-mined memory can match.
    Of those, a row is retired when :func:`junk_reason` says so — i.e. the
    quoted turn is short and gives no reason. A correction that explains
    itself ("never X because Y") is kept.

    Default action is ``forget``-style deprecation (the row stays, the briefing
    stops showing it, audit ``deprecate``); ``purge=True`` hard-deletes with a
    tombstone. ``apply=False`` only reports.
    """
    from memee.engine.citations import short_hash
    from memee.engine.lifecycle import deprecate_memory, purge_memory
    from memee.storage.audit import ACTION_DELETE, content_hash, log_event
    from memee.storage.brains import active_brain
    from memee.storage.models import MaturityLevel, Memory
    from memee.storage.staging import active_memories

    rows = (
        active_brain(active_memories(session.query(Memory)))
        .filter(
            Memory.content.like(f"{CORRECTION_PREFIX}%"),
            Memory.maturity != MaturityLevel.DEPRECATED.value,
        )
        .order_by(Memory.created_at.asc())
        .all()
    )
    report: dict = {
        "dry_run": not apply, "scanned": len(rows), "matched": 0,
        "kept": 0, "details": [],
    }
    for m in rows:
        why = junk_reason(m.title, m.content, m.type, strict=True)
        if not why:
            report["kept"] += 1
            continue
        report["matched"] += 1
        report["details"].append({
            "id": m.id, "hash": short_hash(m.id), "title": m.title,
            "type": m.type, "maturity": m.maturity, "reason": why,
        })
        if not apply:
            continue
        if purge:
            log_event(
                session, ACTION_DELETE, memory_id=m.id,
                before_hash=content_hash(m.content), actor_agent=AUTO_ACTOR,
            )
            purge_memory(session, m)
        else:
            deprecate_memory(session, m, f"{reason} ({why})")
    if apply:
        session.commit()
    return report
