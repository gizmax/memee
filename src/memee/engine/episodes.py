"""Episodic memory — the record of what happened, when, and why (F2).

A ``Memory`` is distilled knowledge and a ``ContextBlob`` is work still in
flight. Neither is the third thing a personal memory hub owes its user: the
*events* themselves. "Honza was looking for a hotel in Prague on the 12th",
"shipped the Cola campaign, client happy" — a time-ordered log of episodes,
kept apart from the lessons later distilled out of them.

Like the context store, an ``Episode`` skips every knowledge-base mechanism:
no quality gate, no confidence, no maturity, no dedup, no propagation. It
carries the F1 privacy axes (realm + sensitivity), defaulting to the
``personal`` realm because an unmarked event is a personal event, not
institutional knowledge. The hard blocklist (identity documents, credentials)
is rejected before an episode is ever stored; other PII is classified into the
sensitivity axis and **kept** — an episode is the owner's own record, so the
sharing gate lives on the read side (``shared_timeline`` + ``describe(...,
redact=True)`` for MCP and REST), not in the row.

This module owns the write path (``record_episode``), the read path
(``timeline``, realm/brain-filtered), the cross-reference helper
(``link_episode`` — an episode can point at the Memory / ContextBlob / commit
it produced) and retention (``archive_stale_episodes``: fold away, never
delete).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_
from sqlalchemy.orm import Session

from memee.storage.models import (
    DEFAULT_BRAIN_ID,
    Episode,
    current_brain_id,
    utcnow,
)

STATUS_ACTIVE = "active"
STATUS_ARCHIVED = "archived"

# Bounded by the column widths in storage/models.py.
_MAX_TITLE = 500
_MAX_ACTOR = 255
# A commit subject is already a one-liner; anything longer is a body that
# forgot its blank line, and a 500-char title makes an unreadable timeline.
_MAX_COMMIT_TITLE = 120
_MAX_COMMIT_FILES = 12

_HARD_BLOCK_MSG = (
    "hard_blocked: the content contains identity-document, "
    "criminal/immigration, or credential material that Memee never stores."
)

# Control characters never belong in a stored event. A NUL truncates a C
# string, and ESC/BEL let a mined transcript inject ANSI escapes into
# ``memee timeline`` (colour, cursor moves, a cleared screen) — the terminal
# renders whatever the episode body says. TAB / LF / CR are legitimate text
# and survive; everything else in the C0 range plus DEL is dropped.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# The sensitivity ceiling a *shared* read (MCP, REST) renders at. Mirrors
# ``realm_filter.SENSITIVITY_INTERNAL`` without importing it at module level.
SHARED_SENSITIVITY_CEILING = "internal"

# Per-session episode cap (2026-09-10). One MCP client recorded 199 episodes
# in 8 days — one per step, not one per event. Beyond the cap, a session's
# further ``episode_record`` calls fold into its newest episode as summary
# lines. The CLI (a human typing) is not capped; see ``record_episode_capped``.
EPISODES_PER_SESSION_ENV = "MEMEE_EPISODES_PER_SESSION"
DEFAULT_EPISODES_PER_SESSION = 3
SESSION_WINDOW = timedelta(minutes=60)
# The merged summary's ceiling; oldest lines are dropped first.
MAX_MERGED_SUMMARY_CHARS = 2048
# How a capped write remembers which session it belongs to — a ``refs``
# entry, so no schema change: ``{"type": "session", "id": <key>}``.
SESSION_REF_TYPE = "session"


# ── Brain scoping (mirrors storage.brains.brain_clause, for Episode) ──────


def _brain_clause(brain_id: str | None = None):
    """This episode belongs to ``brain_id`` (default brain also admits NULL)."""
    bid = brain_id or current_brain_id()
    if bid == DEFAULT_BRAIN_ID:
        return or_(Episode.brain_id == bid, Episode.brain_id.is_(None))
    return Episode.brain_id == bid


# ── Text hygiene ──────────────────────────────────────────────────────────


def _strip_control(text: str | None) -> str:
    """Drop C0 control characters and DEL, then trim. ``None`` → ``""``."""
    return _CONTROL_RE.sub("", text or "").strip()


# ── Realm classification for episodes ─────────────────────────────────────


def _classify_episode_realm(text: str) -> str:
    """Realm for an unmarked episode, defaulting to ``personal``.

    Reuses ``storage.realms.classify_realm`` (personal-life markers → personal,
    current-work markers → project) but flips its ``professional`` fallback to
    ``personal``: for an *event* store, "no personal/project signal" means a
    personal event, not institutional knowledge. Explicit professional
    episodes are still possible by passing ``realm=`` to ``record_episode``.
    """
    from memee.engine.realm_filter import REALM_PERSONAL, REALM_PROFESSIONAL
    from memee.storage.realms import classify_realm

    r = classify_realm(text or "")
    return REALM_PERSONAL if r == REALM_PROFESSIONAL else r


def classify_event_realm(text: str) -> str:
    """Realm for an *auto-minted* event: personal only on a positive signal.

    The two automatic sources — a finished agent session and a git commit —
    are work by construction, so the personal-defaulting rule that is right
    for a hand-typed diary entry is wrong for them: it filed every commit and
    every coding session as ``personal``, which both hid them from the default
    timeline (and the persona's "now") and, on a Pro brain with the personal
    realm disabled, refused the write outright.

    So: a positive personal-life signal (family, home, holiday, health…) wins
    and the event is ``personal``; everything else — including
    ``classify_realm``'s ``professional`` default — is ``project``, the realm
    that means "what I'm on now".
    """
    from memee.engine.realm_filter import REALM_PERSONAL, REALM_PROJECT
    from memee.storage.realms import classify_realm

    return (
        REALM_PERSONAL
        if classify_realm(text or "") == REALM_PERSONAL
        else REALM_PROJECT
    )


# ── Write path ────────────────────────────────────────────────────────────


def record_episode(
    session: Session,
    title: str,
    summary: str = "",
    *,
    detail: str = "",
    project: str | None = None,
    actor: str = "",
    outcome: str | None = None,
    occurred_at: datetime | None = None,
    realm: str | None = None,
    sensitivity: str | None = None,
    refs: list | None = None,
    actor_session: str = "",
    commit: bool = True,
) -> Episode:
    """Record one episode. Redacts PII, classifies realm + sensitivity, audits.

    Pipeline (mirrors the F1 write-time discipline, minus the quality gate —
    an episode is a record, not a claim):

      1. **hard blocklist** — identity documents / credentials are rejected
         outright (``ValueError``), never stored;
      2. **control characters** — C0 / DEL are stripped from every text field
         (a NUL truncates, an ESC injects ANSI into ``memee timeline``);
      3. **sensitivity** — classified from the content (regex PII cascade)
         unless the caller pins it; an explicit lower level forces redaction;
      4. **realm** — classified (personal-defaulting) unless the caller pins it;
      5. **redaction** — credentials always go; other PII is scrubbed only
         above the row's ceiling, which for an auto-classified row *is* the
         content's own level — so **an episode stores the user's PII intact**;
      6. **provenance** — ``actor`` resolves from the argument or the current
         agent; an audit event is appended.

    Step 5 is deliberate and is the one place this differs from a Memory. An
    episode is the user's own record of their own life — "called Jana on
    +420 …", "confirmed the booking with hotel@example.com" — and an episodic
    timeline that has redacted the phone number it exists to remember is
    useless to its owner. The row therefore keeps the text and carries the
    honest ``sensitivity`` label instead, and **the sharing gate lives on the
    read side**: the owner-local CLI (``memee timeline``) shows the body,
    while every non-owner surface — MCP ``timeline_read``, REST
    ``GET /episodes`` — goes through :func:`describe` with ``redact=True``
    and :func:`shareable`, which re-redact to the ``internal`` ceiling and
    withhold ``secret``-tier rows outright.

    A caller that *does* pin a lower ``sensitivity`` than the content warrants
    still forces redaction at write time (``sensitivity="internal"`` on a body
    containing an email scrubs the email), which is how a deliberately
    shareable episode is recorded.
    """
    from memee.provenance import current_agent
    from memee.redaction import classify_sensitivity, redact_pii
    from memee.storage.audit import ACTION_EPISODE_RECORD, log_event
    from memee.storage.realms import is_hard_blocked

    title = _strip_control(title)
    if not title:
        raise ValueError("episode needs a title")
    summary = _strip_control(summary)
    detail = _strip_control(detail)
    outcome = _strip_control(outcome) or None

    # Everything the episode says, for classification + the blocklist gate.
    blob = "\n".join(p for p in (title, summary, detail, outcome or "") if p)
    if is_hard_blocked(blob):
        raise ValueError(_HARD_BLOCK_MSG)

    sens = (sensitivity or "").strip() or classify_sensitivity(blob)
    resolved_realm = (
        str(getattr(realm, "value", realm)).strip()
        if realm
        # Filed under a project it is work, unless its text says otherwise.
        else classify_event_realm(blob) if (project or "").strip()
        else _classify_episode_realm(blob)
    )
    # Realm is a privacy axis — an out-of-enum value (a CLI typo like
    # ``--realm personl``) must not be stored verbatim, mislabelling the row's
    # privacy. Reject an explicit bad value; the classifier only ever returns a
    # valid one.
    from memee.storage.realms import Realm

    _valid_realms = {r.value for r in Realm}
    if resolved_realm not in _valid_realms:
        raise ValueError(
            f"unknown realm '{resolved_realm}' — use one of "
            f"{', '.join(sorted(_valid_realms))}"
        )

    # F4: on a Pro brain with the personal realm disabled org-wide, a personal
    # episode must be refused — same gate every Memory write applies. Without it
    # an employee's private timeline persisted on a company brain that opted out
    # of holding personal data.
    from types import SimpleNamespace

    from memee import plugins

    allowed, reason = plugins.check_write_allowed(
        SimpleNamespace(realm=resolved_realm), session
    )
    if not allowed:
        raise ValueError(reason or "the personal realm is disabled by policy")

    # Credentials always go. Other PII is scrubbed only when the caller pinned
    # a ceiling *below* what the content classifies as — see the docstring:
    # storage keeps the owner's own PII, the read surfaces gate it.
    def _clean(text: str | None) -> str | None:
        if not text:
            return text
        return redact_pii(text, level=sens)

    actor = (actor or current_agent("")).strip()[:_MAX_ACTOR]

    if refs is not None and not isinstance(refs, list):
        refs = [refs]

    episode = Episode(
        brain_id=current_brain_id(),
        realm=resolved_realm,
        sensitivity=sens,
        title=_clean(title)[:_MAX_TITLE],
        summary=_clean(summary),
        detail=_clean(detail),
        project=(project or None),
        actor=actor or None,
        outcome=_clean(outcome),
        refs=list(refs) if refs else [],
        status=STATUS_ACTIVE,
        occurred_at=occurred_at or utcnow(),
    )
    session.add(episode)
    session.flush()

    log_event(
        session, ACTION_EPISODE_RECORD,
        actor_agent=actor, actor_session=actor_session,
    )

    if commit:
        session.commit()
    return episode


def episodes_per_session() -> int:
    """``MEMEE_EPISODES_PER_SESSION`` (default 3); ``0`` or garbage → default."""
    import os

    raw = os.environ.get(EPISODES_PER_SESSION_ENV, "").strip()
    try:
        value = int(raw) if raw else DEFAULT_EPISODES_PER_SESSION
    except ValueError:
        return DEFAULT_EPISODES_PER_SESSION
    return value if value > 0 else DEFAULT_EPISODES_PER_SESSION


def _session_episodes(session: Session, session_key: str, now: datetime) -> list[Episode]:
    """Active episodes this session recorded inside the rolling window, newest first.

    The window bounds the scan (a brain's last hour of episodes is a handful
    of rows); the session match is on the ``refs`` entry, in Python, because
    ``refs`` is a JSON column.
    """
    since = now - SESSION_WINDOW
    rows = (
        session.query(Episode)
        .filter(
            _brain_clause(),
            Episode.status == STATUS_ACTIVE,
            Episode.created_at >= since,
        )
        .order_by(Episode.created_at.desc(), Episode.id.desc())
        .all()
    )
    wanted = {"type": SESSION_REF_TYPE, "id": session_key}
    return [e for e in rows if wanted in (e.refs or [])]


def _fold_summary(existing: str | None, line: str) -> str:
    """Append ``line`` to ``existing``, dropping the oldest lines past the cap."""
    lines = [ln for ln in (existing or "").split("\n")]
    if lines == [""]:
        lines = []
    lines.append(line)
    text = "\n".join(lines)
    while len(text) > MAX_MERGED_SUMMARY_CHARS and len(lines) > 1:
        lines.pop(0)
        text = "\n".join(lines)
    return text[-MAX_MERGED_SUMMARY_CHARS:] if len(text) > MAX_MERGED_SUMMARY_CHARS else text


def record_episode_capped(
    session: Session,
    title: str,
    summary: str = "",
    *,
    session_key: str,
    cap: int | None = None,
    actor_session: str = "",
    commit: bool = True,
    **kwargs,
) -> tuple[Episode, bool]:
    """``record_episode`` with a per-session cap; returns ``(episode, merged)``.

    At most ``cap`` (default ``MEMEE_EPISODES_PER_SESSION`` = 3) episodes per
    ``session_key`` inside a rolling 60-minute window, per brain. Under the
    cap this is ``record_episode`` plus a session ref. At the cap the call
    *merges*: a ``- HH:MM <title>`` line is appended to the session's newest
    episode's ``summary`` (capped at ~2 KB, oldest lines dropped) and
    ``merged=True`` comes back with that existing row. Nothing is lost — the
    step is still on the timeline — it just stops being an episode of its
    own.

    ``session_key`` is the caller's: the MCP transport/session id when there
    is one, else an agent label. The CLI never calls this — a human typing
    ``memee episode record`` is not spam.
    """
    from memee.redaction import redact_pii
    from memee.storage.audit import ACTION_EPISODE_RECORD, log_event
    from memee.storage.realms import is_hard_blocked

    if not session_key:
        raise ValueError("record_episode_capped needs a session_key")
    limit = cap if (cap is not None and cap > 0) else episodes_per_session()
    now = utcnow()
    recent = _session_episodes(session, session_key, now)

    if len(recent) < limit:
        refs = list(kwargs.pop("refs", None) or [])
        refs.append({"type": SESSION_REF_TYPE, "id": session_key})
        episode = record_episode(
            session, title, summary,
            refs=refs, actor_session=actor_session, commit=commit, **kwargs,
        )
        return episode, False

    # Merge into the newest episode of this session.
    newest = recent[0]
    clean_title = _strip_control(title).strip()
    if not clean_title:
        raise ValueError("episode needs a title")
    if is_hard_blocked(clean_title):
        raise ValueError(_HARD_BLOCK_MSG)
    when = kwargs.get("occurred_at") or now
    stamp = when.strftime("%H:%M")
    line = redact_pii(f"- {stamp} {clean_title}", level=newest.sensitivity or "internal")
    newest.summary = _fold_summary(newest.summary, line)
    session.flush()
    log_event(
        session, ACTION_EPISODE_RECORD,
        actor_agent=(kwargs.get("actor") or "").strip()[:_MAX_ACTOR],
        actor_session=actor_session,
    )
    if commit:
        session.commit()
    return newest, True


def episode_from_commit(
    session: Session,
    message: str,
    *,
    project: str | None = None,
    files: list | None = None,
    actor: str = "",
    sha: str = "",
    occurred_at: datetime | None = None,
    commit: bool = True,
) -> Episode:
    """Record a commit as an episode: subject → title, body + files → summary.

    A commit is the most reliable event a developer produces — dated, titled
    and already written in their own words — so it is the second source (after
    a finished session) that can fill a timeline without anyone typing into it.

    Deliberately *opt-in*: this is a helper the caller invokes
    (``memee episode from-commit``), not a side effect wired into the Stop
    hook's diff review.

    Realm uses :func:`classify_event_realm`, the same rule the SessionEnd
    miner applies: a positive personal-life signal makes it ``personal``,
    everything else is ``project``. ``record_episode``'s personal-defaulting
    fallback is right for a diary entry and wrong here — it filed
    ``fix(uploader): set a timeout`` as a personal event, hiding every work
    commit from the default timeline.
    """
    raw = (message or "").strip()
    if not raw:
        raise ValueError("episode needs a commit message")

    subject, _, body = raw.partition("\n")
    title = subject.strip()
    if len(title) > _MAX_COMMIT_TITLE:
        title = title[: _MAX_COMMIT_TITLE - 1].rstrip() + "…"

    parts: list[str] = []
    body = body.strip()
    if body:
        parts.append(body)
    paths = [str(f).strip() for f in (files or []) if str(f).strip()]
    if paths:
        shown = paths[:_MAX_COMMIT_FILES]
        more = len(paths) - len(shown)
        listing = ", ".join(shown) + (f" (+{more} more)" if more > 0 else "")
        parts.append(f"Files: {listing}")
    summary = "\n\n".join(parts)

    refs: list[dict] = []
    if (sha or "").strip():
        refs.append({"type": "commit", "id": sha.strip()})

    return record_episode(
        session,
        title,
        summary,
        project=project,
        actor=actor,
        occurred_at=occurred_at,
        refs=refs or None,
        realm=classify_event_realm(
            "\n".join(part for part in (title, summary) if part)
        ),
        commit=commit,
    )


# ── Read path ─────────────────────────────────────────────────────────────


def _resolve(session: Session, id_or_prefix: str) -> Episode | None:
    """Look up an episode by full id or unambiguous prefix."""
    raw = (id_or_prefix or "").strip()
    if not raw:
        return None
    direct = session.get(Episode, raw)
    if direct is not None:
        return direct
    candidates = (
        session.query(Episode)
        .filter(Episode.id.like(f"{raw}%"))
        .limit(2)
        .all()
    )
    return candidates[0] if len(candidates) == 1 else None


def timeline(
    session: Session,
    *,
    project: str | None = None,
    realm=None,
    since: datetime | None = None,
    include_personal: bool = False,
    include_archived: bool = False,
    limit: int = 50,
) -> list[Episode]:
    """Newest-first episodes for the active brain, realm-filtered.

    Realm filtering reuses the F1 policy helpers so the timeline honours the
    same "personal is private unless opted in" rule as every other read
    surface:

      * ``realm=`` (a value or list) — explicit realm allow-list, honoured
        verbatim (an owner asking for their personal timeline gets it);
      * otherwise the allow-list is resolved from the brain policy —
        professional + project by default, personal added only when
        ``include_personal`` is set or the policy shares personal.

    So the default call (``include_personal=False``) keeps personal episodes
    out of a cross-agent timeline, matching ``router._sharing_filters``.
    Archived episodes are excluded unless ``include_archived``.
    """
    from memee.engine.realm_filter import current_brain_policy, read_realms

    q = session.query(Episode).filter(_brain_clause())
    if not include_archived:
        q = q.filter(Episode.status == STATUS_ACTIVE)

    if realm is not None:
        if isinstance(realm, (str,)) or hasattr(realm, "value"):
            allowed = [str(getattr(realm, "value", realm))]
        else:
            allowed = [str(getattr(r, "value", r)) for r in realm]
    else:
        policy = current_brain_policy(session)
        allowed = read_realms(
            policy, include_personal=include_personal, scope="all-agents"
        )
    q = q.filter(Episode.realm.in_(allowed))

    if project is not None:
        q = q.filter(Episode.project == project)
    if since is not None:
        q = q.filter(Episode.occurred_at >= since)

    return (
        q.order_by(Episode.occurred_at.desc(), Episode.created_at.desc())
        .limit(max(1, limit))
        .all()
    )


# ── Cross-references ──────────────────────────────────────────────────────


def link_episode(
    session: Session,
    episode_id: str,
    memory_id: str,
    *,
    ref_type: str = "memory",
    commit: bool = True,
) -> Episode | None:
    """Add a reference from an episode to a Memory / context / commit.

    ``refs`` is a JSON list of ``{"type": ref_type, "id": memory_id}``; a
    duplicate link is a no-op. Returns the episode, or ``None`` if unknown.
    """
    episode = _resolve(session, episode_id)
    if episode is None:
        return None
    ref = {"type": ref_type, "id": memory_id}
    existing = list(episode.refs or [])
    if ref not in existing:
        existing.append(ref)
        episode.refs = existing
        session.flush()
        if commit:
            session.commit()
    return episode


# ── Retention ─────────────────────────────────────────────────────────────


def archive_stale_episodes(
    session: Session,
    *,
    ttl_days: int | None = None,
    now: datetime | None = None,
    commit: bool = True,
) -> int:
    """Archive (never delete) episodes older than the retention window.

    ``ttl_days`` defaults to ``settings.episode_ttl_days`` (180,
    ``MEMEE_EPISODE_TTL_DAYS``). Compares against ``occurred_at``. Returns the
    number of episodes archived. Brain-scoped like every other read/write.
    """
    if ttl_days is None:
        from memee.config import settings

        ttl_days = settings.episode_ttl_days
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=max(0, int(ttl_days)))

    stale = (
        session.query(Episode)
        .filter(
            _brain_clause(),
            Episode.status == STATUS_ACTIVE,
            Episode.occurred_at < cutoff,
        )
        .all()
    )
    if not stale:
        return 0

    from memee.storage.audit import ACTION_EPISODE_ARCHIVE, log_event

    for episode in stale:
        episode.status = STATUS_ARCHIVED
    log_event(session, ACTION_EPISODE_ARCHIVE)

    if commit:
        session.commit()
    return len(stale)


# ── Sharing gate (non-owner read surfaces) ────────────────────────────────
#
# An episode row keeps the owner's PII on purpose (see ``record_episode``), so
# every surface that is not the owner's own terminal has to gate it. Two rules,
# both applied by MCP ``timeline_read`` and REST ``GET /episodes``:
#
#   * ``shareable`` — a ``secret``-tier row (payment card, national id) never
#     leaves the machine at all, redacted or not;
#   * ``describe(..., redact=True)`` — everything else is rendered at the
#     ``internal`` ceiling, so an email or phone number comes back
#     ``[REDACTED]``.
#
# Memories are *withheld* above the internal ceiling rather than redacted;
# episodes are redacted because the event (its date, project and shape) is
# still useful once the PII inside it is gone, whereas a redacted lesson is
# not a lesson. The ``secret`` tier is the line where withholding wins.


def _redactor(redact: bool):
    if not redact:
        return lambda text: text
    from memee.redaction import redact_pii

    return lambda text: redact_pii(text or "", level=SHARED_SENSITIVITY_CEILING)


def shareable(episode: Episode) -> bool:
    """May this episode be rendered on a non-owner surface at all?"""
    from memee.engine.realm_filter import _sensitivity_rank

    sens = getattr(episode, "sensitivity", None) or SHARED_SENSITIVITY_CEILING
    return _sensitivity_rank(sens) <= _sensitivity_rank("confidential")


def shared_realm(realm, include_personal: bool):
    """Validate an explicit ``realm=`` asked for by a non-owner surface.

    ``timeline`` honours ``realm=`` verbatim — right for the owner's CLI, and
    a hole everywhere else: ``timeline_read(realm="personal")`` and
    ``GET /episodes?realm=personal`` returned the private timeline while
    ``include_personal`` was still ``False``. A shared surface must ask for
    the personal realm the same way anything else does.

    Returns the realm list to pass through; raises ``ValueError`` when personal
    was requested without the opt-in.
    """
    if realm is None:
        return None
    values = (
        [realm] if isinstance(realm, str) or hasattr(realm, "value") else list(realm)
    )
    names = [str(getattr(v, "value", v)).strip().lower() for v in values if v]
    if not names:
        return None
    from memee.engine.realm_filter import REALM_PERSONAL

    if REALM_PERSONAL in names and not include_personal:
        raise ValueError(
            "realm='personal' needs include_personal=true — personal episodes "
            "are withheld from shared reads by default"
        )
    return names


def shared_timeline(session: Session, **kwargs) -> list[Episode]:
    """:func:`timeline` for a non-owner surface: personal opt-in + secret dropped.

    Callers still redact what they render (``describe(..., redact=True)``).
    """
    include_personal = bool(kwargs.get("include_personal", False))
    kwargs["realm"] = shared_realm(kwargs.get("realm"), include_personal)
    return [e for e in timeline(session, **kwargs) if shareable(e)]


# ── Serialization ─────────────────────────────────────────────────────────


def describe(episode: Episode, *, redact: bool = False) -> dict:
    """JSON-serializable view of one episode, for MCP and ``--format json``.

    ``redact=True`` is the *shared* view: title / summary / detail / outcome
    go through ``redact_pii`` at the ``internal`` ceiling, so the email or
    phone number an episode legitimately stores for its owner does not leave
    the machine through MCP or the REST API. The owner-local CLI passes the
    default and sees the body it recorded.
    """
    _r = _redactor(redact)
    return {
        "id": episode.id,
        "title": _r(episode.title),
        "summary": _r(episode.summary or ""),
        "detail": _r(episode.detail or ""),
        "project": episode.project or "",
        "actor": episode.actor or "",
        "outcome": _r(episode.outcome or ""),
        "realm": episode.realm,
        "sensitivity": episode.sensitivity,
        "status": episode.status,
        "refs": episode.refs or [],
        "occurred_at": episode.occurred_at.isoformat() if episode.occurred_at else None,
        "created_at": episode.created_at.isoformat() if episode.created_at else None,
    }
