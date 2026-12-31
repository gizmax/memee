"""Proactive Memee — the features that used to run only when someone asked.

``memee insight`` and ``memee interview`` were built as pull-only commands, and
in practice nobody ran them: ``insight_events`` and ``interview_questions``
stayed empty for the life of the brain. This module is the thin scheduler that
makes them run on their own, without making them noisy:

* **Dream pass** (:func:`run_insight_pass`) — every night: compute the insight
  signals (contradictions, failing lessons, stale canon, recurring themes),
  add the local model's connected narrative when an endpoint is configured,
  persist an ``insight_events`` row per item, and write a short digest to
  ``<MEMEE_HOME>/briefs/insight-YYYYMMDD.md`` that can be read over coffee.
* **Question pass** (:func:`run_interview_pass`) — mint the day's interview
  question while the machine is idle, so the answer is one command away.
* **SessionStart notice** (:func:`session_start_notice`) — the only surface an
  agent session sees: at most two insight headlines (each told *once*, ack and
  snooze respected) and a one-line ``1 question waiting`` pointer (once a
  day). The question text itself never enters an agent's context — an agent
  mid-task has nothing to gain from being interviewed. Per-prompt briefs never
  call this.

Kill switches (all default on; ``MEMEE_QUIET=1`` silences the session notice):

``MEMEE_DREAM_INSIGHT=0``     no nightly insight pass / digest
``MEMEE_INSIGHT_LLM=0``       no model narrative (existing switch)
``MEMEE_INSIGHT_DIGEST=0``    compute + persist, but write no digest file
``MEMEE_SESSION_NOTICE=0``    nothing at SessionStart
``MEMEE_DREAM_INTERVIEW=0``   dream does not mint the day's question
``MEMEE_INTERVIEW=0``         no interview at all (existing switch)

Nothing here ever raises into its caller: a proactive feature that breaks a
dream cycle or a session start is worse than one that stays silent.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from memee.storage.models import InsightEvent

logger = logging.getLogger(__name__)

STATUS_SHOWN = "shown"          # included in a nightly digest
STATUS_SURFACED = "surfaced"    # told to an agent at SessionStart

#: An insight that is still true this many days after it was surfaced is worth
#: one more mention; before that it has been said and is not repeated.
SURFACE_COOLDOWN_DAYS = 14
#: At most this many insight headlines per SessionStart.
SESSION_MAX_INSIGHTS = 2
#: Digest files kept in ``briefs/``.
DIGEST_RETAIN = 30
DIGEST_PREFIX = "insight-"

# Digest order: most actionable first, themes (a tag count — the weakest
# signal) last.
_SESSION_ORDER = ("contradictions", "failing", "stale_canon", "themes")
# What an agent session is told. Themes stay in the digest: "this tag came up
# 9 times" is a reading-over-coffee observation, not a thing to interrupt a
# session with.
_NOTICE_SECTIONS = ("contradictions", "failing", "stale_canon")

_FALSEY = ("0", "false", "no", "off")


def env_flag(name: str, default: bool = True) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in _FALSEY


def llm_configured() -> bool:
    """True only when the operator pointed Memee at a model on purpose.

    ``settings.llm_base_url`` has a generic loopback default, so its mere
    presence says nothing; an explicit ``MEMEE_SESSION_LLM_BASE_URL`` or
    ``MEMEE_LLM_BASE_URL`` does. A default install never reaches for a network.
    """
    from memee.config import settings

    return bool(
        (settings.session_llm_base_url or "").strip()
        or (os.environ.get("MEMEE_LLM_BASE_URL") or "").strip()
    )


def _now(now: datetime | None = None) -> datetime:
    return now or datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _event_rows(session: Session, status: str, key: str | None = None):
    from memee.engine.insight import _brain_clause

    q = session.query(InsightEvent).filter(
        _brain_clause(), InsightEvent.status == status,
    )
    if key is not None:
        q = q.filter(InsightEvent.key == key)
    return q


def has_marker(session: Session, key: str, status: str,
               *, within: timedelta | None = None,
               now: datetime | None = None) -> bool:
    """Whether ``(key, status)`` was recorded (optionally within ``within``)."""
    cutoff = (_now(now) - within) if within else None
    for row in _event_rows(session, status, key).all():
        if cutoff is None or (_aware(row.created_at) or cutoff) >= cutoff:
            return True
    return False


def mark(session: Session, key: str, status: str, *,
         memory_id: str | None = None, now: datetime | None = None) -> None:
    """Record ``(key, status)``; refresh the timestamp when it already exists."""
    existing = _event_rows(session, status, key).first()
    if existing is not None:
        existing.created_at = _now(now)
        return
    session.add(InsightEvent(
        key=key[:500], memory_id=memory_id, status=status, created_at=_now(now),
    ))


# ── Nightly insight pass ──────────────────────────────────────────────────


def digest_path(now: datetime | None = None) -> Path:
    from memee.bar.briefs import briefs_dir

    return briefs_dir() / f"{DIGEST_PREFIX}{_now(now).strftime('%Y%m%d')}.md"


def _write_digest(text: str, now: datetime | None = None) -> Path | None:
    """Atomic write of today's digest; rotates old digests. ``None`` on failure."""
    import tempfile

    path = digest_path(now)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=".insight.", suffix=".md.tmp", delete=False,
        ) as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
            tmp = Path(fh.name)
        os.replace(tmp, path)
    except OSError as exc:
        logger.debug("insight digest write failed: %s", exc)
        return None

    try:
        old = sorted(
            (p for p in path.parent.iterdir()
             if p.is_file() and p.name.startswith(DIGEST_PREFIX)
             and p.suffix == ".md"),
            key=lambda p: p.name, reverse=True,
        )
        for stale in old[DIGEST_RETAIN:]:
            stale.unlink()
    except OSError:
        pass
    return path


def _item_count(data: dict) -> int:
    return sum(len(data.get(k) or []) for k in _SESSION_ORDER)


def run_insight_pass(
    session: Session,
    *,
    days: int = 7,
    dry_run: bool = False,
    question: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """The nightly insight pass. Returns a stats dict, never raises.

    ``dry_run`` computes everything (including the digest text) but persists
    nothing and writes no file. ``question`` (the day's interview question, if
    one was minted) is appended to the digest as a pointer.
    """
    from memee.engine import insight

    stats: dict = {"items": 0, "narrative": False, "digest": None, "enabled": True}
    if not env_flag("MEMEE_DREAM_INSIGHT"):
        stats["enabled"] = False
        return stats

    try:
        data = insight.generate_insight(session, days=days)
    except Exception as exc:
        logger.debug("insight generation failed: %s", exc)
        stats["error"] = str(exc)
        return stats

    stats["items"] = _item_count(data)
    stats["sections"] = {k: len(data.get(k) or []) for k in _SESSION_ORDER}

    if stats["items"] == 0 and not question:
        return stats

    narrative = None
    if stats["items"] and llm_configured() and insight.llm_enabled():
        from memee.config import settings

        narrative = insight.synthesize_insight(
            session, data, base_url=(settings.session_llm_base_url or None),
        )
    stats["narrative"] = bool(narrative)

    text = insight.format_insight(data, narrative=narrative)
    if question:
        text = (
            text.rstrip("\n")
            + f"\n\n## One question for you\n{question['question']}\n"
            "Answer with `memee interview`.\n"
        )
    stats["text"] = text

    if dry_run:
        return stats

    try:
        for section in _SESSION_ORDER:
            for it in data.get(section) or []:
                mark(session, it["key"], STATUS_SHOWN, memory_id=it.get("ref"),
                     now=now)
        session.commit()
    except Exception as exc:
        session.rollback()
        logger.debug("insight events not persisted: %s", exc)
        stats["error"] = str(exc)

    if env_flag("MEMEE_INSIGHT_DIGEST"):
        written = _write_digest(text, now)
        stats["digest"] = str(written) if written else None
    return stats


# ── Nightly interview pass ────────────────────────────────────────────────


def run_interview_pass(session: Session, *, dry_run: bool = False) -> dict | None:
    """Mint (or re-find) today's interview question. ``None`` when there is
    none — feature off, budget spent, or nothing worth asking.

    ``dry_run`` only *looks*: the candidate is computed but not persisted, so a
    preview never spends the day's slot.
    """
    from memee.engine import interview

    if not env_flag("MEMEE_DREAM_INTERVIEW") or not interview.enabled():
        return None
    try:
        if dry_run:
            existing = interview.open_question(session)
            if existing:
                return existing
            if interview.quiet() or interview.max_per_day() <= 0:
                return None
            return interview.pick_candidate(session)
        return interview.next_question(session)
    except Exception as exc:
        session.rollback()
        logger.debug("interview pass failed: %s", exc)
        return None


# ── SessionStart notice ───────────────────────────────────────────────────


def _pick_for_session(session: Session, now: datetime) -> list[tuple[str, dict]]:
    from memee.engine import insight

    data = insight.generate_insight(session)
    cooldown = timedelta(days=SURFACE_COOLDOWN_DAYS)
    out: list[tuple[str, dict]] = []
    for section in _NOTICE_SECTIONS:
        for it in data.get(section) or []:
            if has_marker(session, it["key"], STATUS_SURFACED,
                          within=cooldown, now=now):
                continue
            out.append((section, it))
            if len(out) >= SESSION_MAX_INSIGHTS:
                return out
    return out


def session_start_notice(session: Session, *, now: datetime | None = None) -> str | None:
    """The proactive lines for a SessionStart briefing, or ``None``.

    Consumes what it returns: an insight shown here is marked ``surfaced`` and
    not repeated for :data:`SURFACE_COOLDOWN_DAYS`; the question pointer is
    shown once per UTC day. Ack/snooze are honoured because the candidates
    come from :func:`insight.generate_insight`, which drops silenced items.
    """
    from memee.engine import interview

    if interview.quiet() or not env_flag("MEMEE_SESSION_NOTICE"):
        return None
    now = _now(now)
    lines: list[str] = []
    try:
        if env_flag("MEMEE_DREAM_INSIGHT"):
            for section, it in _pick_for_session(session, now):
                ref = f" [mem:{it['ref'][:8]}]" if it.get("ref") else ""
                lines.append(
                    f"- {it['headline']} — {it['detail']}.{ref}"
                )
                mark(session, it["key"], STATUS_SURFACED,
                     memory_id=it.get("ref"), now=now)
        if lines:
            lines.insert(0, "Memee noticed (acknowledge with `memee insight ack`):")

        if interview.enabled() and env_flag("MEMEE_DREAM_INTERVIEW"):
            day_key = f"interview-line:{now.strftime('%Y-%m-%d')}"
            if (interview.open_question(session) is not None
                    and not has_marker(session, day_key, STATUS_SURFACED)):
                lines.append("1 question waiting — memee interview")
                mark(session, day_key, STATUS_SURFACED, now=now)
        if lines:
            session.commit()
    except Exception as exc:
        session.rollback()
        logger.debug("session notice failed: %s", exc)
        return None
    return "\n".join(lines) if lines else None
