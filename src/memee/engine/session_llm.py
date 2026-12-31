"""Session write-back, part 2 — the LLM extractor that runs OUT of the hook.

``engine/transcript.py``'s regex heuristics (correction / marker / handoff)
run synchronously inside the SessionEnd hook, bounded by a 15s timeout —
right, because they're free (no network call) and a hook must return fast.
But they only catch what was *phrased* as a correction. Everything else a
session taught — a decision made, a gotcha discovered mid-debugging, a fact
about the user's setup mentioned in passing — is invisible to regex and
needs a model to read the conversation and judge relevance.

That model call cannot live in the hook. The operator's local endpoint is
sometimes down for minutes at a time (a GPU job queue holds the model while
it loads, "Server disconnected"/"Connection reset" is Tuesday, not an
incident), and a hook that blocks on it is a hook Claude Code kills at the
timeout and a hook the operator eventually disables. So the split:

  1. ``enqueue_session`` — called from the SessionEnd hook path (see
     ``engine/transcript.learn_from_transcript``). Writes one
     ``SessionLearnQueue`` row and returns. No network call, no LLM,
     never raises — exactly as cheap as everything else that hook does.
  2. ``drain`` — the worker. Run it by hand (``memee learn --drain``), from
     a LaunchAgent/cron alongside ``memee dream-schedule``, or from a dream
     pass. It claims due rows, condenses each transcript, calls the LLM
     (a primary plus an optional fallback, each with its own model and
     key, ``MEMEE_SESSION_LLM_*``), and stages what survives the quality gate.

Everything this module writes lands with ``status="staged"``
(``storage.staging``) — never straight into circulation. A human (or the
inbox app) reviews it via ``memee stage list`` / ``stage commit`` / the
existing inbox surfaces. Nothing here is exempt from the realm classifier,
the hard blocklist, or the audit trail; it is exempt from nothing the
regular ``memory_record`` path enforces except "goes live immediately".
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from memee.storage.models import SessionLearnQueue

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_DONE = "done"
STATUS_FAILED = "failed"


def _brain_clause():
    """This queue row belongs to the active brain (NULL admits the default).

    NOT ``storage.brains.brain_clause`` / ``active_brain`` — despite the
    generic-looking name, that helper's expression is hardcoded to
    ``Memory.brain_id`` (see its module docstring's own example), so using
    it against a different table's query silently references a column from
    a table that was never joined in. ``engine/episodes.py`` hit the same
    thing and defines its own local clause; this mirrors that.
    """
    from sqlalchemy import or_

    from memee.storage.models import DEFAULT_BRAIN_ID, SessionLearnQueue, current_brain_id

    bid = current_brain_id() or DEFAULT_BRAIN_ID
    if bid == DEFAULT_BRAIN_ID:
        return or_(SessionLearnQueue.brain_id == bid, SessionLearnQueue.brain_id.is_(None))
    return SessionLearnQueue.brain_id == bid

VALID_ITEM_TYPES = ("lesson", "anti_pattern", "decision", "fact")
#: Default cap on items per session (``MEMEE_SESSION_LLM_MAX_ITEMS``). Was 5;
#: intake outran curation, and the measured keep-rate of items 4-5 was low.
MAX_ITEMS_PER_SESSION = 3
MAX_ITEMS_ENV = "MEMEE_SESSION_LLM_MAX_ITEMS"

#: Where an item applies, as the model marks it. ``project`` items are linked
#: to the session's project (``ProjectMemory``) — the router's existing
#: project-scope rules then keep them home; ``general`` items are left
#: unlinked, i.e. global. Both are also recorded in ``Memory.context
#: ["applies_to"]`` so the distinction survives a missing project row.
SCOPE_PROJECT = "project"
SCOPE_GENERAL = "general"
_GENERAL_SYNONYMS = frozenset({
    "general", "global", "cross-project", "cross_project", "crossproject",
    "all", "any", "universal",
})


def max_items() -> int:
    """Items kept per session: ``MEMEE_SESSION_LLM_MAX_ITEMS`` (1-10), else 3."""
    import os

    try:
        v = int(os.environ.get(MAX_ITEMS_ENV, "").strip())
    except (TypeError, ValueError):
        return MAX_ITEMS_PER_SESSION
    return max(1, min(10, v))


def normalize_scope(raw) -> str:
    """``general`` for an explicit cross-project marking, else ``project`` —
    an unmarked item stays home, the conservative direction."""
    key = str(raw or "").strip().lower()
    return SCOPE_GENERAL if key in _GENERAL_SYNONYMS else SCOPE_PROJECT

# ── Condensation ─────────────────────────────────────────────────────────

CONDENSE_MAX_CHARS = 8_000
CORRECTION_EXCERPT_CHARS = 500
SUMMARY_EXCERPT_CHARS = 800
TOOL_ERROR_EXCERPT_CHARS = 300
MAX_TOOL_ERRORS = 5
EXCHANGE_QUESTION_CHARS = 250
EXCHANGE_ANSWER_CHARS = 450
_CORRECTION_HEAD_CHARS = 200


def _tool_error_snippets(path) -> list[str]:
    """Tool calls that errored and were later retried successfully.

    "It failed, then the agent fixed it" is exactly the shape of a gotcha
    worth a lesson — closer to the transcript's ground truth than anything
    a regex over prose can find. Best-effort: an unreadable/malformed
    transcript, or one with no tool traffic at all, yields ``[]``.
    """
    import json as _json

    from memee.engine.transcript import _flatten_content, _read_transcript_text

    raw_text = _read_transcript_text(path)
    if not raw_text:
        return []

    pending: dict[str, str] = {}          # tool_use_id -> tool name
    errors: list[tuple[str, str]] = []    # (name, error excerpt), first-seen order
    fixed_names: set[str] = set()

    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = _json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(entry, dict) or entry.get("isMeta"):
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else entry.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use":
                use_id = str(block.get("id") or "")
                name = str(block.get("name") or "")
                if use_id and name:
                    pending[use_id] = name
            elif btype == "tool_result":
                use_id = str(block.get("tool_use_id") or "")
                name = pending.pop(use_id, "")
                if not name:
                    continue
                if block.get("is_error"):
                    text = _flatten_content(block.get("content"))
                    if len(errors) < MAX_TOOL_ERRORS * 4:
                        errors.append((name, text[:TOOL_ERROR_EXCERPT_CHARS]))
                else:
                    fixed_names.add(name)

    out: list[str] = []
    for name, text in errors:
        if name in fixed_names:
            out.append(f"Tool `{name}` failed, then later succeeded. Error was: {text}")
        if len(out) >= MAX_TOOL_ERRORS:
            break
    return out


def _is_plain_conversation(path) -> bool:
    """A Codex rollout or a ``memee gateway`` log: every assistant turn is an
    answer to the person. Claude Code transcripts mix answers with progress
    notes, so they keep the correction-and-summary digest."""
    import json as _json

    from memee.engine.transcript import codex_meta

    if codex_meta(path):
        return True
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as fh:
            first = _json.loads(fh.readline())
    except (OSError, ValueError):
        return False
    return isinstance(first, dict) and str(first.get("client") or "").startswith("gateway")


def _answers_only(turns) -> list:
    """The person's turns, each with the last thing the agent said before the
    next one. What a coding agent writes in between is progress."""
    kept: list = []
    for turn in turns:
        if turn.role == "assistant" and kept and kept[-1].role == "assistant":
            kept[-1] = turn
        else:
            kept.append(turn)
    return kept


def _exchanges(turns, budget: int) -> list[str]:
    """Question-and-answer excerpts spread evenly over the conversation, in
    order, within ``budget`` characters."""
    pairs: list[str] = []
    question = ""
    for turn in turns:
        text = " ".join(turn.text.split())
        if turn.role == "user":
            question = text
        elif turn.role == "assistant" and question and text:
            pairs.append(f"User: {question[:EXCHANGE_QUESTION_CHARS]}\n"
                         f"Assistant: {text[:EXCHANGE_ANSWER_CHARS]}")
            question = ""
    room = budget // (EXCHANGE_QUESTION_CHARS + EXCHANGE_ANSWER_CHARS + 30)
    if len(pairs) <= room:
        return pairs
    if room < 2:
        return pairs[-room:] if room else []
    step = (len(pairs) - 1) / (room - 1)
    return [pairs[round(i * step)] for i in range(room)]


def condense_transcript(path, *, project: str = "") -> tuple[str, int]:
    """A condensed digest of ``path`` for the LLM prompt, and its turn count.

    Reuses :func:`transcript.parse_transcript` — same harness-noise
    stripping, same tail-read cap for a huge file — then keeps only what's
    worth a model call: turns that read like a correction (plus the
    assistant reply that answered them), the session's own final summary,
    tool calls that failed and were then fixed, and, with the room left,
    excerpts of the conversation. Capped at
    :data:`CONDENSE_MAX_CHARS` so a long session never blows the local
    model's context. Never raises: an unparseable transcript yields
    ``("", 0)``.
    """
    from memee.engine.transcript import _CORRECTION, _MARKER, _PROHIBITION, parse_transcript

    try:
        turns = parse_transcript(path)
    except Exception as exc:  # pragma: no cover — parse_transcript is defensive itself
        logger.debug("session_llm: condense failed to parse %s: %s", path, exc)
        return "", 0
    if not turns:
        return "", 0

    picked: list[str] = []
    last_assistant = ""
    for turn in turns:
        if turn.role == "assistant":
            last_assistant = turn.text
            continue
        if turn.role != "user":
            continue
        head = turn.text[:_CORRECTION_HEAD_CHARS]
        if _MARKER.search(turn.text) or _CORRECTION.search(head) or _PROHIBITION.search(head):
            picked.append(f"User (correction-like): {turn.text[:CORRECTION_EXCERPT_CHARS]}")
            if last_assistant.strip():
                picked.append(
                    f"Assistant (context before the correction): "
                    f"{last_assistant[:CORRECTION_EXCERPT_CHARS]}"
                )

    for turn in reversed(turns):
        if turn.role == "assistant" and turn.text.strip():
            picked.append(f"Assistant (final summary): {turn.text[:SUMMARY_EXCERPT_CHARS]}")
            break

    try:
        picked.extend(_tool_error_snippets(path))
    except Exception as exc:  # pragma: no cover — never sink condensation over this
        logger.debug("session_llm: tool-error scan failed for %s: %s", path, exc)

    # A choice agreed in the middle is neither a correction nor the final
    # summary; use the rest of the budget for the conversation itself.
    used = sum(len(x) + 2 for x in picked)
    talk = turns if _is_plain_conversation(path) else _answers_only(turns)
    picked = _exchanges(talk, CONDENSE_MAX_CHARS - used) + picked

    if not picked:
        # Nothing correction- or summary-shaped survived (a quiet, uneventful
        # session). Fall back to a handful of substantive turns from each end
        # rather than sending the model an empty prompt — it is still allowed
        # to (and usually will) return zero items.
        substantive = [t for t in turns if len(t.text.strip()) >= 20]
        sample = substantive[:3] + substantive[-3:]
        for t in sample:
            who = "User" if t.role == "user" else "Assistant"
            picked.append(f"{who}: {t.text[:400]}")

    from memee.redaction import redact_secrets

    # Credentials pasted into a session never travel to the model, local or
    # not — the same redaction everything this worker stores goes through.
    body = redact_secrets("\n\n".join(picked))
    if len(body) > CONDENSE_MAX_CHARS:
        body = body[:CONDENSE_MAX_CHARS] + "\n…[truncated]"
    return body, len(turns)


# ── Prompt + response parsing ───────────────────────────────────────────

def _system_prompt(limit: int) -> str:
    """The extraction instructions. Deliberately domain- and
    language-neutral: no vocabulary or examples from any one profession."""
    return (
        "You are reviewing ONE finished session between a human and an AI "
        "agent, already condensed to the parts most likely to matter: turns "
        "that read like a correction, the agent's own final summary, any "
        "tool failures that were later fixed, and shortened excerpts of "
        "the conversation. The human may work in ANY "
        "profession and write in ANY language, so judge by substance, not "
        "by topic, and write each item in the language of the session.\n\n"
        f"Extract 0 to {limit} items. An item qualifies ONLY if it would "
        "change how a FUTURE session acts: someone starting fresh months "
        "from now would do something differently because they read it. "
        "Only these kinds qualify:\n"
        "- decision: a choice that was made, WITH the reason (and what it "
        "was chosen over, when stated).\n"
        "- anti_pattern: a mistake or pitfall, WITH what triggers it and "
        "what goes wrong; add what to do instead when known.\n"
        "- lesson: a non-obvious way something behaves, learned the hard "
        "way, with when it applies.\n"
        "- fact: a durable fact about the user's setup, tools, constraints "
        "or preferences that their own files do not already say.\n\n"
        "Do NOT extract:\n"
        "- narration of what this session did, finished or changed;\n"
        "- anything the work product, its files or its version history "
        "already record;\n"
        "- status updates, plans, to-dos or next steps;\n"
        "- generic good practice any competent professional already knows;\n"
        "- one-off details that will not come up again.\n"
        "Every item states its WHY or WHEN inside \"content\"; if you cannot "
        "say why it matters or when it applies, leave it out. Returning ZERO "
        "items is the normal, expected outcome for most sessions; fewer, "
        "durable items beat many.\n\n"
        "Mark each item's \"scope\": \"project\" when it only matters for "
        "this particular project, matter, case, client or codebase; "
        "\"general\" when it would hold for this person's other work too.\n\n"
        "Respond ONLY with a single JSON object, no prose, no markdown "
        "fences:\n"
        '{"items": [{"type": "decision|anti_pattern|lesson|fact", '
        '"title": "<short, specific, self-contained>", '
        '"content": "<one to three sentences, including WHY/WHEN>", '
        '"scope": "project|general", '
        '"tags": ["..."], '
        '"trigger": "<anti_pattern only: when this happens>", '
        '"consequence": "<anti_pattern only: what goes wrong>", '
        '"alternative": "<anti_pattern only: what to do instead>", '
        '"confidence": 0.0}]}'
    )


def build_messages(condensed: str, *, project: str = "") -> list[dict]:
    """Chat messages asking the model to extract durable items from one
    condensed session."""
    proj = f" (project: {Path(project).name})" if project else ""
    user = (
        f"Condensed session{proj}:\n\n{condensed}\n\n"
        "Extract durable items as instructed. Zero items is a fine answer."
    )
    return [
        {"role": "system", "content": _system_prompt(max_items())},
        {"role": "user", "content": user},
    ]


def parse_items(reply: str) -> list[dict]:
    """Normalise the model's JSON reply into 0-:func:`max_items` validated
    item dicts, each with a ``scope`` (:func:`normalize_scope`).

    Tolerant of a chatty/thinking model (reuses
    :func:`llm_extract.extract_json`'s brace-balanced scan) and of a
    malformed or missing ``items`` field — either yields ``[]`` rather than
    raising, which is what lets a garbage reply be "skip gracefully", not a
    worker crash.
    """
    from memee.engine.llm_extract import extract_json

    raw = extract_json(reply)
    if not isinstance(raw, dict):
        return []
    items = raw.get("items")
    if not isinstance(items, list):
        return []

    out: list[dict] = []
    cap = max_items()
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        content = str(it.get("content") or "").strip()
        if not title or not content or title.lower() == content.lower():
            continue
        typ = str(it.get("type") or "lesson").strip().lower()
        if typ not in VALID_ITEM_TYPES:
            typ = "lesson"
        tags_raw = it.get("tags")
        tags = (
            [str(t).strip() for t in tags_raw if str(t).strip()]
            if isinstance(tags_raw, list) else []
        )
        try:
            confidence = float(it.get("confidence"))
        except (TypeError, ValueError):
            confidence = 0.5
        confidence = max(0.0, min(1.0, confidence))
        out.append({
            "type": typ,
            "title": title[:500],
            "content": content,
            "tags": tags[:5],
            "trigger": str(it.get("trigger") or "").strip(),
            "consequence": str(it.get("consequence") or "").strip(),
            "alternative": str(it.get("alternative") or "").strip(),
            "confidence": confidence,
            "scope": normalize_scope(it.get("scope")),
        })
        if len(out) >= cap:
            break
    return out


# ── Endpoint call, with fallback ────────────────────────────────────────


def _same_url(a: str | None, b: str | None) -> bool:
    return (a or "").rstrip("/").lower() == (b or "").rstrip("/").lower()


def configured_endpoints(
    *,
    base_url: str | None = None,
    fallback_base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    fallback_model: str | None = None,
    fallback_api_key: str | None = None,
) -> list:
    """The session-LLM endpoints in priority order: ``[primary]`` or
    ``[primary, fallback]``, each an :class:`llm_extract.Endpoint` with its
    *own* model and key.

    Primary: ``base_url`` → ``MEMEE_SESSION_LLM_BASE_URL`` → the importer's
    ``MEMEE_LLM_BASE_URL``; model ``MEMEE_SESSION_LLM_MODEL`` →
    ``MEMEE_LLM_MODEL``; key ``MEMEE_SESSION_LLM_API_KEY`` →
    :func:`llm_extract.resolve_api_key` for that URL.

    Fallback: ``MEMEE_SESSION_LLM_FALLBACK_BASE_URL`` (dropped when empty or
    equal to the primary); model ``MEMEE_SESSION_LLM_FALLBACK_MODEL`` →
    ``MEMEE_LLM_MODEL`` when the fallback *is* the importer's endpoint → the
    primary's model; key ``MEMEE_SESSION_LLM_FALLBACK_API_KEY`` →
    ``resolve_api_key`` for the fallback URL. The primary's key is never
    sent to the fallback.
    """
    from memee.config import settings
    from memee.engine.llm_extract import Endpoint, resolve_api_key

    p_url = base_url or settings.session_llm_base_url or settings.llm_base_url
    p_model = model or settings.session_llm_model or settings.llm_model
    p_key = resolve_api_key(api_key or settings.session_llm_api_key or None, p_url)
    out = [Endpoint(base_url=p_url, model=p_model, api_key=p_key, role="primary")]

    f_url = fallback_base_url or settings.session_llm_fallback_base_url
    if f_url and not _same_url(f_url, p_url):
        f_model = (
            fallback_model
            or settings.session_llm_fallback_model
            or (settings.llm_model if _same_url(f_url, settings.llm_base_url) else "")
            or p_model
        )
        f_key = resolve_api_key(
            fallback_api_key or settings.session_llm_fallback_api_key or None, f_url,
        )
        out.append(Endpoint(base_url=f_url, model=f_model, api_key=f_key, role="fallback"))
    return out


def call_llm(
    messages: list[dict],
    *,
    endpoint=None,
    base_url: str | None = None,
    fallback_base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
    think: bool = True,
) -> str:
    """Call the session-LLM endpoint, falling back to the secondary one.

    ``endpoint`` (an :class:`llm_extract.Endpoint`, normally the one
    :func:`endpoint_alive` picked for the whole drain) pins the call to that
    one server. Without it the endpoints from :func:`configured_endpoints`
    are tried in order, each with its own model and key. A non-last
    endpoint gets a single attempt (no internal retry), so a hung primary
    costs one timeout, not two, before the fallback is tried; the last one
    keeps one retry. The *queue's* backoff is what handles a persistently
    down endpoint. Raises :class:`llm_extract.LLMError` only after every
    endpoint failed.
    """
    from memee.config import settings
    from memee.engine.llm_extract import LLMError, chat_completion

    eps = [endpoint] if endpoint is not None else configured_endpoints(
        base_url=base_url, fallback_base_url=fallback_base_url,
        model=model, api_key=api_key,
    )
    tmo = timeout if timeout is not None else settings.session_llm_timeout

    errors: list[str] = []
    for i, ep in enumerate(eps):
        last = i == len(eps) - 1
        try:
            return chat_completion(
                messages, base_url=ep.base_url, api_key=ep.api_key, model=ep.model,
                timeout=tmo, retries=1 if last else 0, _resolve_key=False,
                **({} if think else {"think": False}),
            )
        except LLMError as exc:
            errors.append(f"{ep.role}={exc}")
            if not last:
                logger.info(
                    "session_llm: %s endpoint %s unavailable (%s); trying %s",
                    ep.role, ep.base_url, exc, eps[i + 1].base_url,
                )
    if len(errors) == 1:
        raise LLMError(errors[0].split("=", 1)[1])
    raise LLMError("all endpoints failed: " + "; ".join(errors))


# ── Enqueue (called from the hook path) ─────────────────────────────────


EXCLUDE_FILE = "learn-exclude"


def _exclude_patterns() -> list[str]:
    from memee.config import settings

    raw = settings.learn_exclude_paths or ""
    # The file holds for every hook, worker and the dream; the environment only
    # for the one command it is set on.
    try:
        raw += "\n" + (settings.db_path.parent / EXCLUDE_FILE).read_text(encoding="utf-8")
    except (OSError, ValueError):
        pass
    lines = (line.split("#", 1)[0] for line in raw.splitlines())
    return [p.strip() for line in lines for p in line.split(",") if p.strip()]


def excluded_session_dir(path: str | None) -> str:
    """Why a session that ran in ``path`` must not be queued, else ``""``.

    * ``scratch`` — a temp directory (``behavioral._is_scratch``: ``/tmp``,
      ``/var/folders``, the platform temp dir). Throwaway workspaces are not
      projects, and an agent's scratch session teaches nothing durable.
      ``MEMEE_LEARN_SKIP_SCRATCH=0`` turns this off.
    * ``exclude:<glob>`` — ``path`` matches one of ``MEMEE_LEARN_EXCLUDE_PATHS``
      (comma-separated globs, ``~`` expanded; a pattern without glob
      characters also matches everything below it). Empty by default. Use it
      for synthetic sessions, e.g. a nightly self-test harness whose
      good/bad fixture runs would otherwise land in the pen every night.
      The same globs, one per line, may stand in ``~/.memee/learn-exclude``.

    Only the session's working directory is judged, never the transcript's
    own location (Claude Code keeps transcripts under the home dir).
    """
    import fnmatch
    import os

    raw = (path or "").strip()
    if not raw or (os.sep not in raw and not raw.startswith("~")):
        return ""  # a bare project label is not a directory
    try:
        resolved = os.path.realpath(os.path.expanduser(raw))
    except Exception:
        resolved = raw
    from memee.config import settings

    if settings.learn_skip_scratch:
        from memee.engine.behavioral import _is_scratch

        if _is_scratch(resolved):
            return "scratch"
    candidates = {resolved, os.path.abspath(os.path.expanduser(raw))}
    for pat in _exclude_patterns():
        p = os.path.expanduser(pat).rstrip(os.sep) or os.sep
        has_glob = any(c in p for c in "*?[")
        if not has_glob:
            p = os.path.realpath(p)
        for cand in candidates:
            if fnmatch.fnmatchcase(cand, p):
                return f"exclude:{pat}"
            if not has_glob and cand.startswith(p.rstrip(os.sep) + os.sep):
                return f"exclude:{pat}"
    return ""


def enqueue_session(
    session: Session,
    *,
    session_id: str,
    transcript_path: str,
    cwd: str = "",
    project: str = "",
    agent: str = "",
    commit: bool = True,
) -> "SessionLearnQueue | None":
    """Queue one session for later LLM extraction. Cheap; never raises.

    Idempotent per ``session_id`` — a hook that fires twice on the same
    transcript (or a catch-up run that re-mines it) finds the existing row
    and does nothing further, regardless of that row's status. A session
    with no id (an old/foreign transcript with none declared) is not
    queued at all: there is nothing to dedupe it on, and re-queuing it on
    every catch-up run would grow the table unboundedly.
    """
    from memee.storage.models import SessionLearnQueue

    sid = (session_id or "").strip()[:255]
    if not sid or not transcript_path:
        return None
    skip = excluded_session_dir(cwd or project)
    if skip:
        logger.debug("session_llm: not queueing session %s (%s)", sid, skip)
        return None
    try:
        existing = (
            session.query(SessionLearnQueue)
            .filter(_brain_clause())
            .filter(SessionLearnQueue.session_id == sid)
            .first()
        )
        if existing is not None:
            return existing

        row = SessionLearnQueue(
            session_id=sid,
            transcript_path=str(transcript_path),
            cwd=str(cwd or "")[:1024] if cwd else None,
            project=str(project or "")[:1024] if project else None,
            agent=str(agent or "")[:255] if agent else None,
            status=STATUS_PENDING,
        )
        session.add(row)
        if commit:
            session.commit()
        return row
    except Exception as exc:  # pragma: no cover — the hook must survive this
        logger.warning("session_llm: enqueue failed for session %s: %s", sid, exc)
        try:
            session.rollback()
        except Exception:
            pass
        return None


# ── Recording an item (into the staging pen) ─────────────────────────────

_TYPE_TO_MEMORY_TYPE = {
    "lesson": "lesson",
    "anti_pattern": "anti_pattern",
    "decision": "decision",
    # No dedicated "fact" MemoryType exists; OBSERVATION is the closest
    # match ("a fact noticed about the world/setup", not a
    # pattern/decision/lesson/anti-pattern).
    "fact": "observation",
}


def _project_for(session: Session, project: str):
    """The registered project a session ran in; registered on the spot only
    when it is a real directory (never a phantom row for a label or a path
    that no longer exists, never scratch space)."""
    import os

    from memee.storage.projects import find_project, resolve_project

    try:
        proj = find_project(session, project, allow_relative=False)
        if proj is None and os.path.isdir(os.path.expanduser(project)):
            proj = resolve_project(session, project, allow_relative=False)
        return proj
    except Exception as exc:  # pragma: no cover — a missing link is not fatal
        logger.debug("session_llm: project lookup failed for %s: %s", project, exc)
        return None


def record_item(
    session: Session,
    item: dict,
    *,
    project: str = "",
    agent: str = "",
    session_id: str = "",
    client: str = "",
    realm: str | None = None,
    allow_merge: bool = True,
) -> dict:
    """Push one extracted item through the quality gate, into staging.

    ``realm`` pins the memory's realm (otherwise it is classified from the
    text). ``allow_merge=False`` reports a near-duplicate of a circulating
    memory as ``{"status": "duplicate"}`` instead of folding the item into it
    — the right call when the caller promised nothing live would change.

    Mirrors ``engine.transcript.record_candidate`` closely (same gate, same
    dedup/contradiction/realm/audit machinery) with two differences: the
    memory type vocabulary includes ``decision``/``fact``, and an accepted
    item is created with ``status="staged"`` rather than landing live —
    this is LLM-inferred content nobody has reviewed yet.
    """
    from memee.engine.quality_gate import (
        flag_contradictions,
        merge_duplicate,
        run_quality_gate,
    )
    from memee.engine.tag_index import sync_memory_tags
    from memee.engine.transcript import infer_tags
    from memee.provenance import stamp
    from memee.redaction import redact_secrets
    from memee.storage.audit import ACTION_RECORD, log_event
    from memee.storage.models import AntiPattern, Memory, ProjectMemory
    from memee.storage.realms import is_hard_blocked
    from memee.storage.staging import STATUS_STAGED

    title = redact_secrets(item.get("title", ""))
    content = redact_secrets(item.get("content", ""))

    # Hard blocklist (ID documents, criminal/immigration status, bare
    # credentials): never stored, not even staged, not even flagged for
    # review — the realm layer's "not even after an opt-in" guarantee has
    # to hold for LLM-sourced writes exactly as it does for human ones.
    if is_hard_blocked(f"{title}\n{content}"):
        return {
            "status": "rejected", "title": title,
            "issues": ["hard-blocked content (identity/credential material)"],
        }

    memory_type = _TYPE_TO_MEMORY_TYPE.get(item.get("type"), "lesson")
    tags = list(item.get("tags") or [])
    if not tags:
        tags = infer_tags(content, project=project)

    gate = run_quality_gate(session, title, content, tags, memory_type, source="llm",
                            project=project or "")

    if not gate.accepted and gate.merged and not allow_merge:
        return {"status": "duplicate", "title": title,
                "memory_id": gate.merged_id}

    if not gate.accepted and gate.merged:
        existing = session.get(Memory, gate.merged_id)
        if existing is not None:
            merge_duplicate(
                session, existing, content, tags,
                new_title=title, similarity=gate.dedup_similarity,
            )
            return {
                "status": "merged", "memory_id": existing.id, "title": existing.title,
            }

    if not gate.accepted and gate.flagged:
        return {"status": "flagged", "title": title, "issues": list(gate.issues)}

    if not gate.accepted:
        return {"status": "rejected", "title": title, "issues": list(gate.issues)}

    scope = normalize_scope(item.get("scope"))
    ctx = {"applies_to": scope}
    if project:
        ctx["project"] = Path(project).name or project
    memory = Memory(
        type=memory_type,
        title=title,
        content=content,
        tags=list(tags),
        context=ctx,
        confidence_score=gate.initial_confidence,
        source_type=gate.source_type,
        quality_score=gate.quality_score,
        status=STATUS_STAGED,
        realm=realm,
    )
    stamp(memory, agent=agent, session=session_id, default_agent="session-llm")

    from memee import plugins

    plugins.classify_memory(memory)
    allowed, reason = plugins.check_write_allowed(memory, session)
    if not allowed:
        return {
            "status": "rejected", "title": title,
            "issues": [reason or "realm not allowed by policy"],
        }

    session.add(memory)
    session.flush()
    sync_memory_tags(session, memory)
    flag_contradictions(session, memory)

    if memory_type == "anti_pattern":
        session.add(AntiPattern(
            memory_id=memory.id,
            severity="medium",
            trigger=item.get("trigger") or title,
            consequence=(
                item.get("consequence")
                or "Extracted by the session LLM worker; consequence not "
                   "further specified."
            ),
            alternative=item.get("alternative") or "",
        ))

    # Project scope is the ProjectMemory link — the convention the router's
    # "stay home" / foreign-project rules already read. A ``general`` item is
    # left unlinked on purpose: unlinked means global.
    proj = _project_for(session, project) if project and scope == SCOPE_PROJECT else None
    if proj is not None:
        session.add(ProjectMemory(project_id=proj.id, memory_id=memory.id))
        from memee.team import recorded_in

        recorded_in(memory, proj.id)

    log_event(
        session, ACTION_RECORD, memory,
        actor_agent=agent or "session-llm", actor_session=session_id, client=client,
    )

    return {
        "status": "staged", "memory_id": memory.id,
        "type": memory.type, "title": memory.title,
    }


# ── The worker ────────────────────────────────────────────────────────────


def _backoff_seconds(attempts: int) -> float:
    from memee.config import settings

    base = settings.session_llm_backoff_base_seconds
    cap = settings.session_llm_backoff_cap_seconds
    return min(cap, base * (2 ** max(0, attempts - 1)))


def _due_jobs(session: Session, *, limit: int, session_filter: str | None, now: datetime):
    from memee.storage.models import SessionLearnQueue

    q = (
        session.query(SessionLearnQueue)
        .filter(_brain_clause())
        .filter(SessionLearnQueue.status == STATUS_PENDING)
    )
    if session_filter:
        q = q.filter(SessionLearnQueue.session_id == session_filter)
    q = q.filter(
        (SessionLearnQueue.next_attempt_at.is_(None))
        | (SessionLearnQueue.next_attempt_at <= now)
    )
    return q.order_by(SessionLearnQueue.created_at.asc()).limit(max(0, int(limit))).all()


@dataclass
class _JobOutcome:
    session_id: str
    outcome: str  # "staged" | "empty" | "retry" | "failed" | "error"
    items: list[dict] = field(default_factory=list)
    error: str = ""
    #: Usage-judge result (``usage_judge.JudgeResult``), ``None`` when the
    #: judge did not run (disabled, nothing shown, already judged).
    judge: object = None
    #: What booking the verdicts did (``usage_judge.apply_verdicts``).
    judge_receipt: dict | None = None
    #: Prompt sizes in characters, for the report: {"extract": n, "judge": n}.
    prompt_chars: dict = field(default_factory=dict)


@dataclass(frozen=True)
class _JobSpec:
    """Plain-data snapshot of a queue row, safe to hand to a worker thread
    (an ORM instance is bound to the main thread's session)."""

    session_id: str
    transcript_path: str
    project: str
    agent: str
    #: Memories this session was shown (``usage_judge.ShownMemory``), read on
    #: the main thread; empty means the judge has nothing to ask.
    shown: tuple = ()


def _spec(job, session: Session | None = None) -> _JobSpec:
    shown: tuple = ()
    if session is not None:
        try:
            from memee.engine import usage_judge

            if usage_judge.judge_enabled() and not usage_judge.already_judged(
                session, job.session_id
            ):
                shown = tuple(usage_judge.shown_memories(
                    session, job.session_id, job.transcript_path,
                ))
        except Exception as exc:  # pragma: no cover — judging is optional
            logger.debug("session_llm: shown-memory lookup failed: %s", exc)
    return _JobSpec(
        session_id=job.session_id,
        transcript_path=job.transcript_path,
        project=job.project or job.cwd or "",
        agent=job.agent or "",
        shown=shown,
    )


def _extract_one(
    spec: _JobSpec,
    *,
    base_url: str | None,
    fallback_base_url: str | None,
    model: str | None,
    timeout: float | None,
    endpoint=None,
) -> _JobOutcome:
    """The network half of one job: condense, ask the LLM, parse.

    Touches no database session, so it can run on a worker thread. Items come
    back unrecorded (``outcome == "staged"`` with the raw parsed items).
    """
    from memee.engine.llm_extract import LLMError

    path = Path(spec.transcript_path)
    if not path.exists():
        return _JobOutcome(spec.session_id, "failed", error="transcript file no longer exists")

    condensed, turn_count = condense_transcript(path, project=spec.project)
    if not condensed:
        return _JobOutcome(spec.session_id, "empty")

    messages = build_messages(condensed, project=spec.project)
    kw = dict(
        base_url=base_url, fallback_base_url=fallback_base_url,
        model=model, timeout=timeout,
    )
    if endpoint is not None:
        kw["endpoint"] = endpoint
    try:
        from memee.config import get_settings

        reply = call_llm(messages, think=get_settings().session_llm_think, **kw)
    except LLMError as exc:
        return _JobOutcome(spec.session_id, "retry", error=str(exc))
    except Exception as exc:  # pragma: no cover — defensive: never crash the drain loop
        return _JobOutcome(spec.session_id, "retry", error=f"{type(exc).__name__}: {exc}")
    prompt_chars = {"extract": sum(len(m["content"]) for m in messages)}

    # Second, separate call: which of the memories this session was shown did
    # it use or contradict? Separate because it needs different passages of
    # the transcript (where a memory could have been applied, not where the
    # human corrected the agent) and a focused single task keeps a local
    # model's JSON honest. Skipped at zero cost when nothing was shown. A
    # retryable failure retries the WHOLE job: nothing of it is applied
    # until both answers are in, so a retry can never double-count.
    judge = None
    if spec.shown:
        from memee.engine import usage_judge
        from memee.engine.transcript import parse_transcript

        shown = list(spec.shown)
        digest = usage_judge.build_digest(parse_transcript(path), shown)
        if digest:
            jmsgs = usage_judge.build_messages(digest, shown)
            prompt_chars["judge"] = sum(len(m["content"]) for m in jmsgs)
            try:
                jreply = call_llm(jmsgs, **kw)
            except LLMError as exc:
                return _JobOutcome(spec.session_id, "retry", error=f"judge: {exc}")
            except Exception as exc:  # pragma: no cover — defensive
                return _JobOutcome(
                    spec.session_id, "retry", error=f"judge: {type(exc).__name__}: {exc}"
                )
            judge = usage_judge.parse_verdicts(jreply, shown, digest)

    items = parse_items(reply)
    return _JobOutcome(
        spec.session_id, "staged" if items else "empty", items=items,
        judge=judge, prompt_chars=prompt_chars,
    )


def _record_outcome(
    session: Session,
    spec: _JobSpec,
    extracted: _JobOutcome,
    *,
    agent: str,
    client: str,
    dry_run: bool,
) -> _JobOutcome:
    """The database half: push extracted items through the gate into
    staging, and book the usage judge's accepted verdicts."""
    if extracted.outcome not in ("staged", "empty") or dry_run:
        return extracted
    recorded: list[dict] = []
    for item in extracted.items:
        verdict = record_item(
            session, item,
            project=spec.project, agent=agent or spec.agent or "session-llm",
            session_id=spec.session_id, client=client,
        )
        recorded.append(verdict)
    receipt = None
    if extracted.judge is not None:
        from memee.engine import usage_judge

        receipt = usage_judge.apply_verdicts(
            session, extracted.judge,
            session_id=spec.session_id, project=spec.project,
        )
    return _JobOutcome(
        spec.session_id, extracted.outcome, items=recorded,
        judge=extracted.judge, judge_receipt=receipt,
        prompt_chars=extracted.prompt_chars,
    )


def _process_one(
    session: Session,
    job,
    *,
    agent: str,
    client: str,
    dry_run: bool,
    base_url: str | None,
    fallback_base_url: str | None,
    model: str | None,
    timeout: float | None,
) -> _JobOutcome:
    spec = _spec(job, session)
    extracted = _extract_one(
        spec, base_url=base_url, fallback_base_url=fallback_base_url,
        model=model, timeout=timeout,
    )
    return _record_outcome(
        session, spec, extracted, agent=agent, client=client, dry_run=dry_run,
    )


def endpoint_alive(
    *,
    base_url: str | None = None,
    fallback_base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    timeout: float | None = None,
    reasons: list | None = None,
):
    """Probe the session-LLM endpoint(s); return the first live
    :class:`llm_extract.Endpoint`, or ``None``.

    One :func:`llm_extract.probe_endpoint` per endpoint, primary first:
    ``GET /models`` with that endpoint's own key and a short timeout
    (``MEMEE_SESSION_LLM_PROBE_TIMEOUT``), the model must be listed; a
    trivial completion only when ``/models`` is unusable. The result is
    truthy/falsy, so ``if endpoint_alive():`` still reads right;
    :func:`drain` takes it as ``endpoint=`` and pins the whole run to it, so
    a dead primary is probed once per drain, not once per job. ``reasons``
    (optional list) collects ``"role url: why"`` for every endpoint that
    failed — the line an operator needs in the log.
    """
    from memee.config import settings
    from memee.engine import llm_extract

    tmo = timeout if timeout is not None else settings.session_llm_probe_timeout
    for ep in configured_endpoints(
        base_url=base_url, fallback_base_url=fallback_base_url,
        model=model, api_key=api_key,
    ):
        result = llm_extract.probe_endpoint(ep, timeout=tmo)
        if result.ok:
            return ep
        if reasons is not None:
            reasons.append(f"{ep.role} {ep.base_url}: {result.reason}")
    return None


def has_due_jobs(
    session: Session, *, session_filter: str | None = None, now: datetime | None = None,
) -> bool:
    """Is any queue row due right now? A pure DB read, checked *before*
    probing, so an empty queue costs zero network requests."""
    now_dt = now or datetime.now(timezone.utc)
    return bool(_due_jobs(session, limit=1, session_filter=session_filter, now=now_dt))


def drain_if_alive(session: Session, **drain_kw) -> dict:
    """Queue check → one probe → :func:`drain` pinned to the live endpoint.

    What every unattended caller uses (``memee learn --drain --until-empty``
    from the LaunchAgent, dream phase 7). Returns the drain report, or an
    empty report flagged ``queue_empty`` / ``endpoint_down`` — then no row
    was touched and no ``attempts`` were burned.
    """
    base = {"processed": 0, "staged": 0, "empty": 0, "retried": 0,
            "failed": 0, "items_staged": 0, "details": []}
    if not has_due_jobs(
        session, session_filter=drain_kw.get("session_filter"), now=drain_kw.get("now"),
    ):
        return {**base, "queue_empty": True}
    reasons: list[str] = []
    ep = endpoint_alive(
        base_url=drain_kw.get("base_url"),
        fallback_base_url=drain_kw.get("fallback_base_url"),
        model=drain_kw.get("model"),
        reasons=reasons,
    )
    if ep is None:
        return {**base, "endpoint_down": True, "probe": reasons}
    report = drain(session, endpoint=ep, **drain_kw)
    report["endpoint"] = {"role": ep.role, "base_url": ep.base_url, "model": ep.model}
    return report


#: Rows taken per round in ``until_empty`` mode, as a multiple of the worker
#: count — enough to keep every worker busy, small enough that the time budget
#: is checked often.
_BATCH_PER_WORKER = 2


def _iter_extracted(
    session: Session,
    *,
    limit: int,
    session_filter: str | None,
    now_dt: datetime,
    until_empty: bool,
    workers: int,
    deadline: float | None,
    extract_kw: dict,
):
    """Yield ``(job, spec, extracted_outcome)`` for due rows, LLM calls done.

    The LLM calls of one batch run on a thread pool (``workers`` wide); the
    yields happen on the caller's thread, in queue order, so the caller's
    database writes stay single-threaded. A job whose turn comes after
    ``deadline`` is not started and not yielded — it stays ``pending``.
    """
    from concurrent.futures import ThreadPoolExecutor

    def expired() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    remaining = max(0, int(limit))
    while True:
        if expired():
            return
        batch = workers * _BATCH_PER_WORKER if until_empty else remaining
        if batch <= 0:
            return
        jobs = _due_jobs(session, limit=batch, session_filter=session_filter, now=now_dt)
        if not jobs:
            return
        specs = [_spec(j, session) for j in jobs]

        def run(spec: _JobSpec):
            if expired():
                return None
            try:
                return _extract_one(spec, **extract_kw)
            except Exception as exc:  # pragma: no cover — defensive
                return _JobOutcome(
                    spec.session_id, "retry", error=f"{type(exc).__name__}: {exc}"
                )

        if workers > 1 and len(specs) > 1:
            with ThreadPoolExecutor(max_workers=min(workers, len(specs))) as pool:
                results = list(pool.map(run, specs))
        else:
            results = [run(s) for s in specs]

        produced = 0
        retried = 0
        for job, spec, res in zip(jobs, specs, results):
            if res is None:
                continue
            produced += 1
            retried += res.outcome == "retry"
            yield job, spec, res
        if not until_empty or produced == 0:
            return
        # Circuit breaker: a whole batch of retryable failures means the
        # endpoint went away mid-run. Stop taking new batches; every further
        # job would only wait out a timeout and burn an attempt.
        if retried == produced:
            return


def drain(
    session: Session,
    *,
    limit: int = 5,
    session_filter: str | None = None,
    dry_run: bool = False,
    agent: str = "",
    client: str = "",
    now: datetime | None = None,
    base_url: str | None = None,
    fallback_base_url: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
    max_attempts: int | None = None,
    concurrency: int | None = None,
    until_empty: bool = False,
    max_seconds: float | None = None,
    endpoint=None,
) -> dict:
    """Process up to ``limit`` due rows from the session-LLM queue.

    ``endpoint`` pins every LLM call of this run to one
    :class:`llm_extract.Endpoint` (what :func:`drain_if_alive` passes after
    its probe); without it each job tries primary, then fallback.

    ``concurrency`` (default ``settings.session_llm_max_concurrent``, 4)
    runs the LLM calls of a batch in parallel threads; every database
    write still happens on the calling thread, in queue order.

    ``until_empty=True`` ignores ``limit`` and keeps taking batches until no
    row is due or ``max_seconds`` of wall time is spent (a job already
    started always finishes; the budget only stops *new* ones, so rows are
    never abandoned half-way). That is the LaunchAgent mode: run every few
    minutes, make as much progress as the endpoint allows, exit.

    This is the worker half of the split described in the module
    docstring: for each due job it condenses the transcript, calls the
    LLM (with fallback), and stages whatever the model returns through
    the quality gate. Every failure mode is handled without raising:

      * endpoint unreachable / timeout → the row stays ``pending``, with
        exponential backoff (``next_attempt_at``) and a bumped
        ``attempts``; after ``max_attempts`` it flips to ``failed`` and is
        no longer picked up automatically.
      * malformed / empty JSON reply → treated as "nothing to extract"
        (``done``, 0 items) — the endpoint answered, it just had nothing
        durable to say, which is the expected common case.
      * a transcript that vanished since it was queued → ``failed``
        immediately (no amount of retrying fixes a deleted file).

    ``dry_run=True`` extracts and reports what WOULD be staged without
    writing anything — no DB row changes at all, including the queue
    rows' own status/attempts (so a dry run costs nothing to re-run).
    """
    from memee.config import settings

    now_dt = now or datetime.now(timezone.utc)
    max_att = max_attempts if max_attempts is not None else settings.session_llm_max_attempts

    report: dict = {
        "dry_run": bool(dry_run),
        "processed": 0,
        "staged": 0,
        "empty": 0,
        "retried": 0,
        "failed": 0,
        "items_staged": 0,
        "details": [],
    }

    workers = max(1, int(concurrency if concurrency else settings.session_llm_max_concurrent))
    deadline = (
        time.monotonic() + float(max_seconds)
        if max_seconds is not None and max_seconds > 0 else None
    )
    started = time.monotonic()
    extract_kw = dict(
        base_url=base_url, fallback_base_url=fallback_base_url,
        model=model, timeout=timeout,
    )
    if endpoint is not None:
        extract_kw["endpoint"] = endpoint

    for job, spec, extracted in _iter_extracted(
        session,
        limit=limit, session_filter=session_filter, now_dt=now_dt,
        until_empty=until_empty and not dry_run, workers=workers,
        deadline=deadline, extract_kw=extract_kw,
    ):
        report["processed"] += 1
        try:
            outcome = _record_outcome(
                session, spec, extracted,
                agent=agent, client=client, dry_run=dry_run,
            )
        except Exception as exc:  # pragma: no cover — one bad job never stops the drain
            try:
                session.rollback()
            except Exception:
                pass
            outcome = _JobOutcome(job.session_id, "retry", error=f"{type(exc).__name__}: {exc}")

        judge_detail = _tally_judge(report, outcome)
        if dry_run:
            report["details"].append({
                "session_id": outcome.session_id,
                "outcome": outcome.outcome,
                "items": outcome.items,
                "judge": judge_detail,
                "prompt_chars": outcome.prompt_chars,
            })
            if outcome.outcome == "staged":
                report["staged"] += 1
                report["items_staged"] += len(outcome.items)
            elif outcome.outcome == "empty":
                report["empty"] += 1
            continue

        # Live run: update the queue row's own bookkeeping.
        job.attempts = int(job.attempts or 0) + 1
        if outcome.outcome in ("staged", "empty"):
            job.status = STATUS_DONE
            job.next_attempt_at = None
            job.last_error = None
            job.items_recorded = sum(
                1 for v in outcome.items if isinstance(v, dict) and v.get("status") == "staged"
            )
            if outcome.outcome == "staged":
                report["staged"] += 1
                report["items_staged"] += job.items_recorded
            else:
                report["empty"] += 1
        elif outcome.outcome == "failed":
            job.status = STATUS_FAILED
            job.last_error = (outcome.error or "")[:2000]
            report["failed"] += 1
        else:  # "retry" — a retryable failure (endpoint down/timeout/garbage-adjacent)
            job.last_error = (outcome.error or "")[:2000]
            if job.attempts >= max_att:
                job.status = STATUS_FAILED
                report["failed"] += 1
            else:
                job.next_attempt_at = now_dt + timedelta(
                    seconds=_backoff_seconds(job.attempts)
                )
                report["retried"] += 1

        report["details"].append({
            "session_id": outcome.session_id,
            "outcome": outcome.outcome,
            "attempts": job.attempts,
            "status": job.status,
            "error": outcome.error or None,
            "judge": judge_detail,
        })

        try:
            session.commit()
        except Exception as exc:  # pragma: no cover — never let one commit sink the drain
            logger.warning("session_llm: commit failed for session %s: %s", job.session_id, exc)
            try:
                session.rollback()
            except Exception:
                pass

    report["elapsed_seconds"] = round(time.monotonic() - started, 2)
    report["budget_exhausted"] = bool(deadline is not None and time.monotonic() >= deadline)
    return report


def _tally_judge(report: dict, outcome: _JobOutcome) -> dict | None:
    """Fold one job's usage-judge result into the drain report; returns the
    per-session detail (``None`` when the judge did not run)."""
    res = outcome.judge
    if res is None or outcome.outcome not in ("staged", "empty"):
        return None
    report["judged_sessions"] = report.get("judged_sessions", 0) + 1
    for v in res.accepted:
        key = f"verdicts_{v['verdict']}"
        report[key] = report.get(key, 0) + 1
    dropped = sum(res.dropped.values())
    report["verdicts_dropped"] = report.get("verdicts_dropped", 0) + dropped
    reasons = report.setdefault("verdicts_dropped_by", {})
    for reason, n in res.dropped.items():
        reasons[reason] = reasons.get(reason, 0) + n
    detail = res.as_dict()
    if outcome.judge_receipt is not None:
        detail["applied"] = dict(outcome.judge_receipt)
    return detail


def format_drain_report(report: dict) -> str:
    """One line for ``~/.memee/learn.log`` / stderr."""
    judged = ""
    if report.get("judged_sessions"):
        judged = (
            f"; judge: {report.get('judged_sessions', 0)} sessions, "
            f"{report.get('verdicts_used', 0)} used, "
            f"{report.get('verdicts_contradicted', 0)} contradicted, "
            f"{report.get('verdicts_dropped', 0)} dropped"
        )
    if report.get("dry_run"):
        return (
            f"session-llm drain (dry-run): {report.get('processed', 0)} processed, "
            f"{report.get('staged', 0)} would stage "
            f"({report.get('items_staged', 0)} items), "
            f"{report.get('empty', 0)} empty" + judged
        )
    return (
        f"session-llm drain: {report.get('processed', 0)} processed, "
        f"{report.get('staged', 0)} staged ({report.get('items_staged', 0)} items), "
        f"{report.get('empty', 0)} empty, {report.get('retried', 0)} retried, "
        f"{report.get('failed', 0)} failed" + judged
    )
