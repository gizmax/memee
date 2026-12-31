"""Weekly profile synthesis — let the local model notice who you are.

A brain can hold hundreds of episodes ("what happened") and still know almost
nothing about the person: the profile is hand-typed (``memee profile set``)
and the personal realm stays thin because nobody writes durable facts about
themselves in the middle of work. The evidence is already there, though, in
the episode timeline and the personal-realm memories — how this person works,
what they prefer, what they are focused on right now.

Once a week (dream, gated by day of week) the local model reads that evidence
and **proposes** a handful of durable facts. Proposals are:

* **staged, never live.** They land in the staging pen as personal-realm
  observations tagged ``profile-proposal`` and are reviewed like every other
  staged row (``memee stage review``, the inbox, the MCP ``stage_*`` tools).
  Nothing here can change what an agent is told until a human says keep.
* **deduplicated** against the existing profile (the same embedding / lexical
  near-duplicate judge ``profile set`` uses) and against circulating memories
  (the quality gate's dedup — and, unlike the session-LLM drain, a duplicate
  is skipped, never merged into a live row).
* **bound by the realm rules.** Redacted before the model sees them, subject to
  the hard blocklist (identity documents, credentials are dropped, not staged)
  and to the brain's write policy (a Pro brain with the personal realm switched
  off refuses the write).

No endpoint configured, endpoint down or busy, malformed reply, thin evidence:
the pass returns a status and writes nothing. It never fails a dream cycle.

Switches: ``MEMEE_PROFILE_SYNTH=0`` disables; ``MEMEE_PROFILE_SYNTH_DAY``
(``mon``..``sun``, ``0``-``6`` with Monday=0, or ``any``; default ``sun``) picks
the day; ``MEMEE_PROFILE_SYNTH_TIMEOUT`` bounds the model call (seconds).
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

PROPOSAL_TAG = "profile-proposal"
AGENT = "profile-synth"

#: Days of episodes the model reads.
EVIDENCE_DAYS = 30
MAX_EPISODES = 60
MAX_PERSONAL_MEMORIES = 40
#: Below this many episodes there is nothing to generalise from.
MIN_EPISODES = 5
MAX_PROPOSALS = 5
#: A missed gated day is made up once a run is this overdue.
CATCH_UP_DAYS = 8

_DAYS = {
    "mon": 0, "monday": 0, "tue": 1, "tuesday": 1, "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3, "fri": 4, "friday": 4, "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}
_ANY = ("any", "daily", "*", "every")

_SYSTEM = (
    "You maintain the profile of ONE person for their private memory system. "
    "They may work in ANY profession — never assume a domain, a language or "
    "a tool that the evidence does not show.\n\n"
    "You get their recent activity (an episode timeline), some personal notes "
    "already stored, and the profile facts that already exist. Propose 0 to "
    f"{MAX_PROPOSALS} NEW durable facts about the person: how they work, what "
    "they prefer or avoid, what they are focused on right now, recurring "
    "constraints. Rules:\n"
    "- Only facts supported by at least two separate pieces of evidence.\n"
    "- Never repeat or reword a fact that already exists.\n"
    "- No secrets, credentials, identity-document numbers, health or legal "
    "details, or anything about other named people.\n"
    "- Describe habits and preferences, not one-off events.\n"
    "- Returning ZERO proposals is the normal, expected answer when the "
    "evidence is thin. Do not invent.\n\n"
    "Respond ONLY with one JSON object, no prose, no markdown fences:\n"
    '{"proposals": [{"kind": "profile|memory", '
    '"topic": "<short_snake_case_label>", '
    '"title": "<specific, self-contained, 10+ characters>", '
    '"content": "<one to three sentences, with the evidence in brief>", '
    '"tags": ["..."]}]}\n'
    '"profile" = a stable fact about the person; "memory" = a personal '
    "observation worth keeping (current focus, a pattern)."
)


# ── Switches and scheduling ───────────────────────────────────────────────


def enabled() -> bool:
    raw = (os.environ.get("MEMEE_PROFILE_SYNTH") or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def synth_day() -> int | None:
    """Gated weekday (Monday=0), or ``None`` for "any day"."""
    raw = (os.environ.get("MEMEE_PROFILE_SYNTH_DAY") or "sun").strip().lower()
    if raw in _ANY:
        return None
    if raw in _DAYS:
        return _DAYS[raw]
    if raw.isdigit() and 0 <= int(raw) <= 6:
        return int(raw)
    return _DAYS["sun"]


def _timeout() -> float:
    raw = (os.environ.get("MEMEE_PROFILE_SYNTH_TIMEOUT") or "").strip()
    try:
        return max(5.0, float(raw)) if raw else 90.0
    except ValueError:
        return 90.0


def _week_key(now: datetime) -> str:
    iso = now.isocalendar()
    return f"profile-synth:{iso[0]}-W{iso[1]:02d}"


def _last_run(session: Session) -> datetime | None:
    from memee.engine import proactive

    latest = None
    for row in proactive._event_rows(session, proactive.STATUS_SHOWN).filter(
        proactive.InsightEvent.key.like("profile-synth:%")
    ).all():
        when = proactive._aware(row.created_at)
        if when is not None and (latest is None or when > latest):
            latest = when
    return latest


def due(session: Session, now: datetime | None = None) -> tuple[bool, str]:
    """Whether the weekly run is due now, and why not if it is not."""
    from memee.engine import proactive

    now = now or datetime.now(timezone.utc)
    if proactive.has_marker(session, _week_key(now), proactive.STATUS_SHOWN):
        return False, "already_ran_this_week"
    day = synth_day()
    if day is None or now.weekday() == day:
        return True, "scheduled"
    last = _last_run(session)
    if last is not None and now - last >= timedelta(days=CATCH_UP_DAYS):
        return True, "catch_up"
    return False, "not_the_day"


# ── Evidence ──────────────────────────────────────────────────────────────


def _clip(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def gather_evidence(session: Session, now: datetime) -> dict:
    """Episodes, personal memories and existing profile facts, redacted."""
    from memee.engine import episodes
    from memee.engine.profile import get_profile
    from memee.redaction import redact_secrets
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.realms import is_hard_blocked
    from memee.storage.staging import active_memories

    eps = episodes.timeline(
        session,
        realm=["personal", "project", "professional"],
        since=now - timedelta(days=EVIDENCE_DAYS),
        limit=MAX_EPISODES,
    )
    episode_lines = []
    from memee.engine.session_llm import excluded_session_dir

    for e in eps:
        if excluded_session_dir(e.project):
            continue  # a test harness or a temp dir says nothing about the person
        line = _clip(f"{e.title}. {e.summary or ''}", 240)
        if is_hard_blocked(line):
            continue
        episode_lines.append(redact_secrets(line))

    personal = (
        active_brain(active_memories(
            session.query(Memory).filter(Memory.realm == "personal")
        ))
        .order_by(Memory.created_at.desc())
        .limit(MAX_PERSONAL_MEMORIES)
        .all()
    )
    memory_lines = [
        redact_secrets(_clip(f"{m.title}: {m.content}", 240))
        for m in personal
        if not is_hard_blocked(f"{m.title}\n{m.content}")
    ]

    fact_lines = [
        redact_secrets(_clip(f"{f.topic}: {f.content}", 240))
        for f in get_profile(session)
    ]
    return {
        "episodes": episode_lines,
        "memories": memory_lines,
        "facts": fact_lines,
    }


def build_messages(evidence: dict) -> list[dict]:
    def block(title: str, lines: list[str]) -> str:
        body = "\n".join(f"- {ln}" for ln in lines) if lines else "(none)"
        return f"{title}:\n{body}"

    user = "\n\n".join([
        block(f"Recent activity, last {EVIDENCE_DAYS} days", evidence["episodes"]),
        block("Personal notes already stored", evidence["memories"]),
        block("Profile facts that already exist", evidence["facts"]),
        "Propose new durable facts as instructed. Zero is a fine answer.",
    ])
    return [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": user},
    ]


def parse_proposals(reply: str) -> list[dict]:
    """Validated proposals from the model's reply; garbage yields ``[]``."""
    from memee.engine.llm_extract import extract_json

    raw = extract_json(reply or "")
    if not isinstance(raw, dict):
        return []
    items = raw.get("proposals")
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        content = str(it.get("content") or "").strip()
        if not title or not content or title.lower() == content.lower():
            continue
        kind = str(it.get("kind") or "memory").strip().lower()
        topic = re.sub(r"[^a-z0-9]+", "_", str(it.get("topic") or "").lower()).strip("_")
        tags_raw = it.get("tags")
        tags = (
            [str(t).strip().lower() for t in tags_raw if str(t).strip()]
            if isinstance(tags_raw, list) else []
        )
        out.append({
            "kind": "profile" if kind == "profile" else "memory",
            "topic": topic[:80],
            "title": title[:300],
            "content": content,
            "tags": tags[:4],
        })
        if len(out) >= MAX_PROPOSALS:
            break
    return out


# ── The pass ──────────────────────────────────────────────────────────────


#: A proposal this similar (normalised title or body) to a circulating memory
#: restates it. The quality gate's own dedup keys on tags too, and a proposal
#: carries synthetic tags, so the check is done here on the text alone.
_LIVE_DUP_TITLE = 0.85
_LIVE_DUP_BODY = 0.8


def _live_duplicate(session: Session, proposal: dict):
    from difflib import SequenceMatcher

    from memee.storage.brains import active_brain
    from memee.storage.models import MaturityLevel, Memory
    from memee.storage.staging import active_memories

    def norm(text: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (text or "").lower())).strip()

    title, body = norm(proposal["title"]), norm(proposal["content"])
    pool = (
        active_brain(active_memories(session.query(Memory)))
        .filter(Memory.maturity != MaturityLevel.DEPRECATED.value)
        .order_by(Memory.created_at.desc())
        .limit(2000)
        .all()
    )
    for other in pool:
        if title and SequenceMatcher(None, title, norm(other.title)).ratio() >= _LIVE_DUP_TITLE:
            return other
        if body and SequenceMatcher(None, body, norm(other.content)).ratio() >= _LIVE_DUP_BODY:
            return other
    return None


def _stage(session: Session, proposal: dict) -> dict:
    from memee.engine.profile import _normalize_topic, find_near_duplicate_fact, get_fact
    from memee.engine.session_llm import record_item

    topic = proposal["topic"]
    if topic and get_fact(session, _normalize_topic(topic)) is not None:
        return {"status": "duplicate", "title": proposal["title"],
                "reason": "profile topic exists"}
    dup, _score, _method = find_near_duplicate_fact(session, proposal["content"])
    if dup is not None:
        return {"status": "duplicate", "title": proposal["title"],
                "reason": f"near-duplicate of profile fact '{dup.topic}'"}

    live = _live_duplicate(session, proposal)
    if live is not None:
        return {"status": "duplicate", "title": proposal["title"],
                "reason": f"restates [mem:{live.id[:8]}]"}

    tags = [PROPOSAL_TAG] + [t for t in proposal["tags"] if t != PROPOSAL_TAG]
    if proposal["kind"] == "profile" and topic:
        tags.append(f"topic:{topic}")
    return record_item(
        session,
        {
            "type": "fact",
            "title": proposal["title"],
            "content": proposal["content"],
            "tags": tags,
        },
        agent=AGENT,
        realm="personal",
        allow_merge=False,
    )


def run_profile_synthesis(
    session: Session,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> dict:
    """One weekly synthesis run. Returns a stats dict and never raises.

    ``status``: ``disabled`` / ``not_due`` / ``no_endpoint`` / ``thin_evidence``
    / ``llm_unavailable`` / ``done``. ``dry_run`` calls the model and reports
    what it *would* stage, writing nothing (and not consuming the week).
    ``force`` ignores the day gate and the once-a-week guard.
    """
    from memee.engine import proactive

    now = now or datetime.now(timezone.utc)
    stats: dict = {"status": "done", "proposed": 0, "staged": 0,
                   "duplicates": 0, "rejected": 0, "titles": []}
    if not enabled():
        stats["status"] = "disabled"
        return stats
    if not force:
        is_due, why = due(session, now)
        if not is_due:
            stats["status"] = "not_due"
            stats["reason"] = why
            return stats
    if not proactive.llm_configured():
        stats["status"] = "no_endpoint"
        return stats

    try:
        evidence = gather_evidence(session, now)
    except Exception as exc:
        logger.debug("profile synthesis evidence failed: %s", exc)
        stats["status"] = "thin_evidence"
        stats["error"] = str(exc)
        return stats
    if len(evidence["episodes"]) < MIN_EPISODES:
        stats["status"] = "thin_evidence"
        return stats

    from memee.engine.session_llm import call_llm

    try:
        reply = call_llm(build_messages(evidence), timeout=_timeout())
    except Exception as exc:
        logger.info("profile synthesis: endpoint unavailable (%s)", exc)
        stats["status"] = "llm_unavailable"
        return stats

    proposals = parse_proposals(reply)
    stats["proposed"] = len(proposals)
    for proposal in proposals:
        if dry_run:
            stats["titles"].append(proposal["title"])
            continue
        try:
            result = _stage(session, proposal)
        except Exception as exc:
            session.rollback()
            logger.debug("profile proposal failed: %s", exc)
            stats["rejected"] += 1
            continue
        verdict = result.get("status")
        if verdict == "staged":
            stats["staged"] += 1
            stats["titles"].append(proposal["title"])
        elif verdict in ("duplicate", "merged"):
            stats["duplicates"] += 1
        else:
            stats["rejected"] += 1

    if not dry_run:
        try:
            proactive.mark(session, _week_key(now), proactive.STATUS_SHOWN, now=now)
            session.commit()
        except Exception:
            session.rollback()
    return stats
