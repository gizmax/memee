"""Per-prompt briefing trim: do not re-inject what this session already saw.

The UserPromptSubmit hook runs ``memee brief`` on every prompt. Measured on a
real brain over 30 days, 6.8k briefs were issued and the same handful of
pinned / routed bullets were rendered prompt after prompt inside one
conversation — tokens spent re-telling an agent something that is already in
its context window. Two env-tunable levers, both applied on the compact
(hook) path only:

* **Session dedupe** — a bullet already rendered to *this session* within the
  last ``MEMEE_BRIEF_DEDUPE_MINUTES`` (default 30; ``0`` disables) is dropped
  from the next prompt's briefing. Keyed on the hook payload's ``session_id``;
  with no session id nothing is deduped (we cannot tell a repeat from a new
  conversation). **Layer 0 criticals are never deduped** — they are the
  always-on safety net and stay on every briefing.
* **Bullet cap** — ``MEMEE_BRIEF_MAX_BULLETS`` caps the bullets of a
  *per-prompt* briefing (a prompt/task is present); the session-start brief
  keeps the historical 7.

What was suppressed is simply not recorded as shown for this event, so the
layer ledger (``memee adoption --layers``) and outcome learning only ever see
what the agent was actually handed.
"""

from __future__ import annotations

import os
import re
from datetime import timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # stdlib-only at import time: the hook reads prompts first
    from sqlalchemy.orm import Session

DEDUPE_ENV = "MEMEE_BRIEF_DEDUPE_MINUTES"
MAX_BULLETS_ENV = "MEMEE_BRIEF_MAX_BULLETS"
DEFAULT_DEDUPE_MINUTES = 30
#: Bullet cap for a per-prompt briefing. The session-start brief keeps 7.
DEFAULT_PROMPT_MAX_BULLETS = 5
SESSION_START_MAX_BULLETS = 7


PASTE_CHARS_ENV = "MEMEE_BRIEF_PASTE_CHARS"
DEFAULT_PASTE_CHARS = 200

_PASTE_RE = re.compile(
    r"<pasted_content\b[^>]*>(.*?)(?:</pasted_content>|\Z)", re.DOTALL | re.IGNORECASE
)


def prompt_for_routing(prompt: str) -> str:
    """The text a per-prompt briefing should route on.

    Claude Code wraps pasted text in ``<pasted_content id=..>`` blocks. A
    pasted mail / log / spec can be thousands of chars about some *other*
    topic and drowns the user's own (often one-line) question, so the router
    sees: the user's own words, then a capped prefix (``MEMEE_BRIEF_PASTE_CHARS``,
    default 200; 0 drops pastes entirely) of each pasted block. A prompt
    without a paste is returned unchanged.
    """
    if not prompt or "<pasted_content" not in prompt.lower():
        return prompt
    try:
        cap = max(0, int(os.environ.get(PASTE_CHARS_ENV, DEFAULT_PASTE_CHARS)))
    except ValueError:
        cap = DEFAULT_PASTE_CHARS
    pastes = [m.group(1).strip()[:cap] for m in _PASTE_RE.finditer(prompt)]
    own = _PASTE_RE.sub(" ", prompt)
    own = re.sub(r"\s+", " ", own).strip()
    parts = [own] + [p for p in pastes if p and cap]
    return "\n".join(p for p in parts if p)


def dedupe_minutes() -> int:
    try:
        return max(0, int(os.environ.get(DEDUPE_ENV, DEFAULT_DEDUPE_MINUTES)))
    except ValueError:
        return DEFAULT_DEDUPE_MINUTES


# ── The opening prompt, and the quiet group ──
#
# Over 14 days nearly every use of an older memory came from a briefing asked
# for at the start of a task (48 citations), next to none from the lines added
# to each later prompt (5 at most). So the first prompt that finds something
# gets a real task briefing, and later prompts can be left alone: for nobody
# (0, the default), for a fixed share of conversations, or for all (100).
# ``memee eval quiet`` compares the two groups.

QUIET_ENV = "MEMEE_BRIEF_QUIET_PERCENT"
OPENING_TOKENS_ENV = "MEMEE_BRIEF_OPENING_TOKENS"
DEFAULT_OPENING_TOKENS = 800
OPENING_MAX_BULLETS = 8


def quiet_percent(value=None) -> int:
    try:
        raw = os.environ.get(QUIET_ENV, "0") if value is None else value
        return min(100, max(0, int(raw)))
    except (TypeError, ValueError):
        return 0


def is_quiet_session(session_id: str, percent: int) -> bool:
    """Fixed per conversation, so the groups can be told apart afterwards."""
    import hashlib

    sid = (session_id or "").strip()
    if not sid or percent <= 0:
        return False
    return int(hashlib.sha256(sid.encode()).hexdigest()[:8], 16) % 100 < percent


def opening_tokens() -> int:
    """Budget of the opening briefing; 0 turns it off."""
    try:
        return max(0, int(os.environ.get(OPENING_TOKENS_ENV, DEFAULT_OPENING_TOKENS)))
    except ValueError:
        return DEFAULT_OPENING_TOKENS


def is_opening_prompt(session: "Session", session_id: str) -> bool:
    """No prompt of this conversation has been shown a memory yet."""
    sid = (session_id or "").strip()
    if not sid:
        return False
    try:
        from memee.engine.telemetry import BRIEFING_MARKER
        from memee.storage.models import SearchEvent

        return session.query(SearchEvent.id).filter(
            SearchEvent.ranker_version == BRIEFING_MARKER,
            SearchEvent.session_id == sid,
            SearchEvent.query_text != "",
            SearchEvent.returned_count > 0,
        ).first() is None
    except Exception:
        return False


def max_bullets(per_prompt: bool, opening: bool = False) -> int:
    """Bullet cap: env-tunable for per-prompt briefings, 7 at session start."""
    if not per_prompt:
        return SESSION_START_MAX_BULLETS
    if opening and MAX_BULLETS_ENV not in os.environ:
        return OPENING_MAX_BULLETS
    try:
        return max(1, int(os.environ.get(MAX_BULLETS_ENV, DEFAULT_PROMPT_MAX_BULLETS)))
    except ValueError:
        return DEFAULT_PROMPT_MAX_BULLETS


def seen_key(layer: str, ref: str | None) -> str:
    """Dedupe key of one bullet: its handle, or its layer when it has none.

    The staging-backlog line (``L0.65``) carries no handle; it repeats as a
    layer, not as a memory.
    """
    return f"ref:{ref.lower()}" if ref else f"layer:{layer}"


def seen_refs(session: "Session", session_id: str, *, minutes: int | None = None) -> set[str]:
    """Keys of non-critical bullets this session was already shown.

    Best-effort: any failure (un-migrated DB, locked file) means "nothing
    seen", i.e. the briefing is simply not trimmed.
    """
    minutes = dedupe_minutes() if minutes is None else minutes
    sid = (session_id or "").strip()
    if not sid or minutes <= 0:
        return set()
    try:
        from memee.engine.telemetry import BRIEFING_MARKER
        from memee.storage.models import BriefingBullet, SearchEvent, utcnow

        cutoff = utcnow() - timedelta(minutes=minutes)
        rows = (
            session.query(BriefingBullet.layer, BriefingBullet.ref)
            .join(SearchEvent, SearchEvent.id == BriefingBullet.event_id)
            .filter(
                SearchEvent.ranker_version == BRIEFING_MARKER,
                SearchEvent.session_id == sid,
                SearchEvent.created_at >= cutoff,
                BriefingBullet.layer != "L0",
            )
            .all()
        )
    except Exception:
        return set()
    # The staging line's ``ref`` is a digest of its text (for the
    # once-per-session rule below); for the 30-minute dedupe it stays one
    # line per layer, as it always was.
    return {
        seen_key(layer, None if layer in _DIGEST_LAYERS else ref)
        for layer, ref in rows
    }


# ── Once-per-session always-on lines ──
#
# Layer 0.6 (open-context pointers) and Layer 0.65 (the staging backlog) do
# not depend on the prompt: the same pointers rendered on every prompt of a
# session. Measured over 30 days: 990 + 798 renders, ~29k tokens, no
# measurable use. With a session id they are shown on the session's first
# brief (SessionStart) and at most once more, and only with what changed:
# a context pointer the session has not been shown, or a staging line whose
# text (the count) differs. Without a session id nothing changes.

ONCE_ENV = "MEMEE_BRIEF_ALWAYS_ON_ONCE"
#: Layers shown once per session (plus one "it changed" repeat).
ONCE_PER_SESSION_LAYERS = ("L0.6", "L0.65")
#: Layers whose lines carry no handle; their ``ref`` is a text digest.
_DIGEST_LAYERS = frozenset({"L0.65"})
#: Lookback for a session's history; a "session" older than this is new.
ONCE_LOOKBACK_DAYS = 7


def once_per_session_enabled() -> bool:
    return os.environ.get(ONCE_ENV, "1").strip().lower() not in ("0", "false", "no", "off")


def line_digest(text: str) -> str:
    """Short stable digest of a bullet's text (the staging line's ``ref``)."""
    import hashlib

    return "t" + hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()[:11]


def once_history(session: "Session", session_id: str) -> dict[str, list[set[str]]]:
    """Per once-layer, the fingerprints each earlier brief of the session showed.

    ``{"L0.6": [{"ab12cd34"}, {"ef56…"}], "L0.65": [{"t…"}]}`` — one set per
    earlier briefing event that rendered the layer, oldest first. Best-effort:
    any failure reads as "nothing shown yet", i.e. current behaviour.
    """
    sid = (session_id or "").strip()
    if not sid or not once_per_session_enabled():
        return {}
    try:
        from memee.engine.telemetry import BRIEFING_MARKER
        from memee.storage.models import BriefingBullet, SearchEvent, utcnow

        cutoff = utcnow() - timedelta(days=ONCE_LOOKBACK_DAYS)
        rows = (
            session.query(
                SearchEvent.id, SearchEvent.created_at,
                BriefingBullet.layer, BriefingBullet.ref,
            )
            .join(BriefingBullet, BriefingBullet.event_id == SearchEvent.id)
            .filter(
                SearchEvent.ranker_version == BRIEFING_MARKER,
                SearchEvent.session_id == sid,
                SearchEvent.created_at >= cutoff,
                BriefingBullet.layer.in_(ONCE_PER_SESSION_LAYERS),
            )
            .order_by(SearchEvent.created_at, SearchEvent.id)
            .all()
        )
    except Exception:
        return {}
    per_event: dict[str, dict[str, set[str]]] = {}
    order: list[str] = []
    for ev_id, _created, layer, ref in rows:
        if ev_id not in per_event:
            per_event[ev_id] = {}
            order.append(ev_id)
        per_event[ev_id].setdefault(layer, set()).add((ref or "").lower())
    out: dict[str, list[set[str]]] = {}
    for ev_id in order:
        for layer, refs in per_event[ev_id].items():
            out.setdefault(layer, []).append(refs)
    return out


def drop_once_per_session(raw: str, history: dict[str, list[set[str]]]) -> tuple[str, int]:
    """Apply the once-per-session rule to a rendered briefing.

    Per once-layer: never shown this session → keep every line; shown once →
    keep only lines the session has not seen (a new pointer, a changed
    staging count); shown twice → drop the layer. Returns ``(text, dropped)``.
    ``history`` comes from :func:`once_history`; an empty one (no session id,
    rule switched off) leaves the text untouched.
    """
    if not raw or not history:
        return raw, 0
    from memee.engine.telemetry import _LAYER_BY_GLYPH, _LAYER_LINE_RE, _REF_RE

    kept: list[str] = []
    dropped = 0
    for line in raw.splitlines():
        m = _LAYER_LINE_RE.match(line)
        layer = _LAYER_BY_GLYPH.get(m.group("glyph")) if m else None
        if layer in ONCE_PER_SESSION_LAYERS:
            prior = history.get(layer) or []
            if prior:
                if layer in _DIGEST_LAYERS:
                    fp = line_digest(m.group("rest"))
                else:
                    ref = _REF_RE.search(m.group("rest"))
                    fp = ref.group("hash").lower() if ref else line_digest(m.group("rest"))
                seen_any = set().union(*prior)
                if len(prior) >= 2 or fp in seen_any:
                    dropped += 1
                    continue
        kept.append(line)
    return "\n".join(kept), dropped


def drop_repeated(raw: str, seen: set[str]) -> tuple[str, int]:
    """Remove already-shown non-critical bullet lines from a rendered briefing.

    Returns ``(text, dropped)``. Lines that are not bullets (headers, footer,
    token line) pass through untouched; Layer 0 criticals are never dropped.
    """
    if not raw or not seen:
        return raw, 0
    from memee.engine.telemetry import _LAYER_BY_GLYPH, _LAYER_LINE_RE, _REF_RE, LAYER_WARNING

    kept: list[str] = []
    dropped = 0
    for line in raw.splitlines():
        m = _LAYER_LINE_RE.match(line)
        if m:
            layer = _LAYER_BY_GLYPH.get(m.group("glyph"), LAYER_WARNING)
            if layer != "L0":
                ref = _REF_RE.search(m.group("rest"))
                if seen_key(layer, ref.group("hash") if ref else None) in seen:
                    dropped += 1
                    continue
        kept.append(line)
    return "\n".join(kept), dropped
