"""Notes shared with a team (``memee team``).

Your Memee stays yours. A note leaves this computer only when you share it, or
when you turned automatic sharing on for its project. Colleagues' notes arrive
as copies (``Memory.scope == "team"``), so search, briefings and the gateway
work with them like with your own, also offline. A copy is never merged into,
split or retired here: its author and the team server decide about it.

``context["team_note"]`` links a local row to its note on the server: a copy,
or your own original that you shared.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger("memee.team")

SYNC_EVERY = 600  # seconds between background syncs
AUTO_TYPES = ("decision", "anti_pattern", "lesson")
NOTE_TYPES = ("decision", "anti_pattern", "lesson", "pattern", "observation")
MAX_REPLY = 50_000_000


class TeamError(Exception):
    def __init__(self, message: str, code: str = "", status: int = 0):
        super().__init__(message)
        self.code, self.status = code, status


# ── what a reader sees ──


def link(memory) -> dict | None:
    ctx = getattr(memory, "context", None)
    note = ctx.get("team_note") if isinstance(ctx, dict) else None
    return note if isinstance(note, dict) and note.get("id") else None


def is_copy(memory) -> bool:
    return getattr(memory, "scope", None) == "team"


def label(memory) -> str:
    """Whose note this is, or ``""`` for one that is only yours."""
    note = link(memory)
    if not note:
        return ""
    out = []
    if is_copy(memory):
        out.append(f"from {note.get('author') or 'a colleague'}, team")
    if n := note.get("confirmed"):
        out.append(f"confirmed by {n} colleague{'s' if n != 1 else ''}")
    if gone := note.get("retired"):
        out.append(f"⚠ retired in the team by {gone}")
    return " ".join(", ".join(out).split())


def recorded_in(memory, project_id: str) -> None:
    """Remember the project a note was recorded in. Nightly passes link notes
    to more projects; automatic sharing trusts only this one."""
    ctx = memory.context if isinstance(memory.context, dict) else {}
    memory.context = {"home_project": project_id, **ctx}


# ── state ──


def state_path() -> Path:
    from memee.config import settings

    return Path(settings.db_path).parent / "team.json"


def load() -> dict | None:
    try:
        state = json.loads(state_path().read_text())
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and state.get("token") else None


def _save(state: dict) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _state() -> dict:
    state = load()
    if state is None:
        raise TeamError("You are in no team yet. Join with: memee team join URL CODE")
    from memee.storage.models import current_brain_id

    if state.get("brain") != (current_brain_id() or "default"):
        raise TeamError(f"The team belongs to the brain {state.get('brain')}.")
    return state


@contextmanager
def _locked():
    """One sync or share at a time, across processes."""
    path = state_path().with_name("team.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        try:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX)
        except ImportError:
            pass
        yield


# ── the server ──


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the token must not follow a redirect to another host


def check_url(url: str, insecure: bool = False) -> str:
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
        raise TeamError("The address must look like https://team.example.com")
    try:
        local = parts.hostname == "localhost" or ipaddress.ip_address(parts.hostname).is_loopback
    except ValueError:
        local = False
    if parts.scheme == "http" and not local and not insecure:
        raise TeamError("This address is not encrypted. Use https://, or --insecure inside "
                        "a network that encrypts by itself.")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def call(state: dict, method: str, path: str, body: dict | None = None,
         timeout: float = 30) -> dict:
    data = json.dumps(body or {}).encode() if method != "GET" else None
    headers = {"Content-Type": "application/json", "User-Agent": "memee"}
    if state.get("token"):
        headers["Authorization"] = f"Bearer {state['token']}"
    req = urllib.request.Request(state["url"] + path, data=data, headers=headers, method=method)
    # A proxy would read the token of an unencrypted request.
    direct = [urllib.request.ProxyHandler({})] if state["url"].startswith("http://") else []
    try:
        with urllib.request.build_opener(_NoRedirect, *direct).open(req, timeout=timeout) as resp:
            reply = json.loads(resp.read(MAX_REPLY))
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read(100_000))
            code, message = str(err["error"]), str(err["message"])
        except (ValueError, KeyError, TypeError, OSError):
            code, message = "", f"The team server answered {exc.code}."
        raise TeamError(message, code, exc.code) from exc
    except (OSError, ValueError) as exc:
        raise TeamError(f"The team server does not answer ({type(exc).__name__}).",
                        "offline") from exc
    if not isinstance(reply, dict):
        raise TeamError("The team server sent something else than a reply.")
    return reply


def _quote(value: str) -> str:
    return urllib.parse.quote(value, safe="")


# ── joining and leaving ──


def join(session, url: str, code: str, insecure: bool = False) -> dict:
    from memee.storage.models import current_brain_id

    if load():
        raise TeamError("You already are in a team. Leave it first: memee team leave")
    url = check_url(url, insecure)
    reply = call({"url": url}, "POST", "/v1/join", {"code": code})
    state = {"url": url, "token": reply["token"], "server_id": reply["server_id"],
             "org": reply["org"], "me": reply["me"], "spaces": reply["spaces"],
             "cursors": {}, "auto": {}, "brain": current_brain_id() or "default"}
    _save(state)  # before anything can fail: the invitation works only once
    return state


def forget_team(session) -> int:
    """Remove the copies and the links. Your own notes stay as they are."""
    gone = 0
    for m in _linked(session).values():
        gone += _drop(session, m)
    session.commit()
    state_path().unlink(missing_ok=True)
    return gone


def leave(session) -> int:
    with _locked():
        state = _state()
        try:
            call(state, "DELETE", f"/v1/members/{_quote(state['me']['id'])}")
        except TeamError as exc:
            if exc.code not in ("removed", "unknown_token"):
                raise
        return forget_team(session)


# ── local rows ──


def _linked(session) -> dict:
    """note id → local row (a copy or a shared original) of the active brain."""
    from sqlalchemy import String, cast

    from memee.storage.brains import active_brain
    from memee.storage.models import Memory

    rows = active_brain(session.query(Memory)).filter(
        cast(Memory.context, String).like('%"team_note"%'))
    return {note["id"]: m for m in rows if (note := link(m))}


def _relink(memory, note: dict | None) -> None:
    ctx = dict(memory.context) if isinstance(memory.context, dict) else {}
    old = ctx.pop("team_note", None) or {}
    ctx.pop("team_refused", None)
    was = ctx.pop("team_withdrawn", None)
    if note:
        ctx["team_note"] = note
    else:
        # Once out of the team, a note goes back only when its owner shares it.
        # The space it was in is kept, so that it does not go to more people.
        ctx["team_withdrawn"] = old.get("space") or was or True
    memory.context = ctx


def _release(session, memory) -> None:
    """Local decisions that ``memory`` replaced hold again."""
    from sqlalchemy import String, cast

    from memee.engine.supersede import superseded_by, undo
    from memee.storage.models import Memory

    for old in session.query(Memory).filter(cast(Memory.context, String).contains(memory.id)):
        if superseded_by(old) == memory.id:
            undo(session, old, actor="team")


def _drop(session, memory) -> int:
    """Remove a copy, or unlink an own note. Returns the copies removed."""
    from memee.engine.lifecycle import purge_memory
    from memee.storage.audit import ACTION_DELETE, log_event

    if not is_copy(memory):
        _relink(memory, None)
        return 0
    _release(session, memory)
    log_event(session, ACTION_DELETE, memory, actor_agent="team")
    purge_memory(session, memory)
    return 1


def _sha(body: dict) -> str:
    return hashlib.sha256(
        json.dumps([body.get("type"), body.get("title"), body.get("content")]).encode()
    ).hexdigest()[:16]


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _write_copy(session, memory, note: dict):
    """Create or update the local copy of ``note``."""
    from memee.engine.quality_gate import _assess_quality
    from memee.engine.tag_index import sync_memory_tags
    from memee.storage.models import AntiPattern, Decision, Memory, ProjectMemory
    from memee.storage.projects import find_by_name

    body, new = note["body"], memory is None
    if body["type"] not in NOTE_TYPES or not all(
            isinstance(body[k], str) and body[k] for k in ("title", "content")):
        raise ValueError("not a note")
    tags = [t for t in body.get("tags") or [] if isinstance(t, str)]
    if new:
        memory = Memory(scope="team", source_type="human", sensitivity="internal",
                        source_agent=f"team:{note['author']}"[:255],
                        created_at=_when(note["created_at"]))
        session.add(memory)
    memory.type, memory.title, memory.content = body["type"], body["title"], body["content"]
    memory.tags, memory.embedding, memory.summary = tags, None, None
    memory.realm = "professional" if body.get("applies_to") == "general" else "project"
    memory.quality_score = _assess_quality(memory.title, memory.content, tags)
    ctx = dict(memory.context) if isinstance(memory.context, dict) else {}
    # Verdicts about the old text say nothing about the new one.
    for key in ("outdated", "currency", "gloss"):
        ctx.pop(key, None)
    ctx["applies_to"] = body.get("applies_to") or "project"
    memory.context = ctx
    session.flush()
    if body["type"] == "anti_pattern":
        ap = memory.anti_pattern or AntiPattern(memory_id=memory.id)
        ap.severity = body.get("severity") or "medium"
        ap.trigger = body.get("trigger") or memory.title
        ap.consequence = body.get("consequence") or memory.content
        ap.alternative = body.get("alternative") or None
        session.add(ap)
    elif body["type"] == "decision":
        dec = memory.decision or Decision(memory_id=memory.id)
        dec.chosen = body.get("chosen") or memory.title
        session.add(dec)
    if body.get("project"):
        project = find_by_name(session, body["project"])
        if project is None and body["project"] not in tags:
            # Not a project on this computer: the tag keeps saying whose it is.
            memory.tags = [*tags, body["project"]]
        elif project is not None and not session.get(ProjectMemory, (project.id, memory.id)):
            session.add(ProjectMemory(project_id=project.id, memory_id=memory.id))
    sync_memory_tags(session, memory)
    return memory


def _confirmations(memory, before: int, now: int) -> None:
    """Colleagues who confirmed a copy count as evidence for it. Your own note
    only shows the number: its confidence stays yours."""
    from memee.storage.models import MaturityLevel

    memory.alpha = max(1.0, (memory.alpha or 1.0) + now - before)
    memory.confidence_score = memory.alpha / (memory.alpha + (memory.beta or 1.0))
    if now >= 2 and memory.maturity == MaturityLevel.HYPOTHESIS.value:
        memory.maturity = MaturityLevel.TESTED.value


def _stands_in(memory, sha: str, sent: str = "") -> bool:
    """Whether my own note can take the place of a colleague's with this text:
    the same words, in use, and shown where theirs would be."""
    from memee.engine.supersede import out_of_circulation

    mine = _sha({"type": memory.type, "title": memory.title, "content": memory.content})
    return (mine in (sha, sent) and memory.deprecated_at is None
            and memory.realm != "personal" and not out_of_circulation(memory))


def _mine_before(session, note: dict, sha: str):
    """My note that was in this space under an earlier membership."""
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.staging import active_memories

    rows = active_brain(active_memories(session.query(Memory))).filter(
        Memory.title == note["body"]["title"],
        (Memory.scope.is_(None)) | (Memory.scope != "team"))
    return next((m for m in rows if not link(m) and isinstance(m.context, dict)
                 and m.context.get("team_withdrawn") == note["space"]
                 and _stands_in(m, sha)), None)


def _check_stand_ins(session, state: dict) -> None:
    """Where my note stood for a colleague's and no longer can (changed,
    retired, deleted), read the space again so that theirs comes as a copy."""
    rows = _linked(session)
    for nid, sid in (state.get("stand_ins") or {}).items():
        m = rows.get(nid)
        if m is not None and (is_copy(m) or link(m).get("own")):
            continue
        if m is not None:
            if _stands_in(m, link(m).get("sha", ""), link(m).get("sent", "")):
                continue
            _relink(m, None)
        state["cursors"].pop(sid, None)
    session.commit()


def _stand_ins(session) -> dict:
    return {nid: link(m)["space"] for nid, m in _linked(session).items()
            if not is_copy(m) and not link(m).get("own")}


def _apply(session, reply: dict) -> dict:
    """Bring the local copies in line with one page of changes."""
    from memee.storage.audit import ACTION_DEPRECATE, log_event
    from memee.storage.models import MaturityLevel

    stats = {"new": 0, "changed": 0, "retired": 0, "removed": 0}
    rows = _linked(session)
    names = {s["id"]: s["name"] for s in reply["spaces"]}

    for nid, m in list(rows.items()):
        # An own note keeps its link: the space may come back.
        if link(m).get("space") not in names and not link(m).get("own"):
            stats["removed"] += _drop(session, rows.pop(nid))

    for note in reply["notes"]:
        m = rows.get(note["id"])
        if note.get("erased"):
            if m is not None:
                stats["removed"] += _drop(session, rows.pop(note["id"]))
            continue
        body, retired = note["body"], note.get("retired")
        sha = _sha(body)
        old = link(m) if m is not None else {}
        if m is not None and not is_copy(m) and not note.get("own") and old.get("sha") != sha:
            # A colleague's text I had confirmed with my own note has changed.
            _relink(m, None)
            m, old = None, {}
        if m is not None and not is_copy(m) and retired and retired.get("by_me"):
            _relink(m, None)
            continue
        if m is None and retired:
            continue
        fresh = {"id": note["id"], "space": note["space"], "author": note["author"],
                 "confirmed": min(50, max(0, int(note.get("confirmed") or 0))),
                 "rev": note["rev"], "sha": sha, "at": note["updated_at"]}
        if note.get("own"):
            fresh["own"] = True
        if old.get("sent"):
            fresh["sent"] = old["sent"]
        if m is None and not note.get("own"):
            m = _mine_before(session, note, sha)
            if m is not None:
                old = {"confirmed": fresh["confirmed"]}
        # All three: a restored server counts versions again from an older one.
        if m is None or (is_copy(m) and (old.get("rev"), old.get("sha"), old.get("at"))
                         != (note["rev"], sha, note["updated_at"])):
            stats["new" if m is None else "changed"] += 1
            m = _write_copy(session, m, note)
        if retired:
            why = f": {retired['reason']}" if retired.get("reason") else ""
            fresh["retired"] = f"{retired.get('by') or 'an admin'}{why}"
            if is_copy(m) and m.deprecated_at is None:
                m.maturity = MaturityLevel.DEPRECATED.value
                m.deprecated_at = _when(retired["at"])
                m.deprecated_reason = f"Retired in the team by {fresh['retired']}"
                _release(session, m)
                log_event(session, ACTION_DEPRECATE, m, actor_agent="team")
                stats["retired"] += 1
        if is_copy(m) and fresh["confirmed"] != old.get("confirmed", 0):
            _confirmations(m, old.get("confirmed", 0), fresh["confirmed"])
        _relink(m, fresh)
        rows[note["id"]] = m
    session.commit()
    return stats


# ── sharing ──


def payload(session, memory) -> dict:
    """What would be sent, or a :class:`TeamError` saying why nothing is."""
    from memee.engine.scope import SCOPE_CROSS, scope_label
    from memee.engine.supersede import out_of_circulation
    from memee.redaction import classify_sensitivity, redact_secrets
    from memee.storage.realms import is_hard_blocked
    from memee.storage.staging import is_staged

    if is_copy(memory):
        raise TeamError("This note came from the team.")
    if is_staged(memory):
        raise TeamError("This note waits for review. Keep it first: memee stage commit")
    if memory.deprecated_at is not None or out_of_circulation(memory):
        raise TeamError("This note is retired or replaced.")
    if memory.realm == "personal":
        raise TeamError("Personal notes are never shared with a team.")
    projects = [pm.project.name for pm in memory.projects or [] if pm.project is not None]
    general = scope_label(memory) == SCOPE_CROSS or not projects
    body = {
        "type": memory.type, "title": (memory.title or "")[:300], "content": memory.content or "",
        # Housekeeping marks of this Memee mean nothing elsewhere.
        "tags": [t for t in memory.tags or [] if t not in ("needs-review", "ineffective-warning")][:20],
        "project": "" if general else projects[0],
        "applies_to": "general" if general else "project",
    }
    if memory.anti_pattern is not None:
        ap = memory.anti_pattern
        body.update(severity=ap.severity, trigger=ap.trigger or "",
                    consequence=ap.consequence or "", alternative=ap.alternative or "")
    if memory.decision is not None:
        body["chosen"] = memory.decision.chosen or ""
    whole = "\n".join([*(v for v in body.values() if isinstance(v, str)), *body["tags"]])
    if is_hard_blocked(whole) or memory.sensitivity in ("confidential", "secret") or \
            classify_sensitivity(whole) not in ("public", "internal"):
        raise TeamError("This note contains contact details, a password or other sensitive data.")
    return {k: redact_secrets(v) if isinstance(v, str) else v for k, v in body.items()}


def _space_name(state: dict, sid: str | None) -> str:
    return next((s["name"] for s in state["spaces"] if s["id"] == sid), "")


def target(state: dict, memory, space: str | None) -> str:
    """The space a share would go to: the one named, else the one the note was
    in before, else everyone. A note never goes to other readers unasked."""
    old = link(memory) or {}
    ctx = memory.context if isinstance(memory.context, dict) else {}
    before = old.get("space") or ctx.get("team_withdrawn")
    here = _space_name(state, before)
    if space:
        if here and space != here and old.get("own") and not old.get("retired"):
            # A new version elsewhere would show it to the old readers too.
            raise TeamError(f"This note is shared with {here}. To move it, run: "
                            f"memee team erase {memory.id[:8]}, then share it with {space}.")
        return space
    if before and not here:
        raise TeamError("This note was in a space you are not in now. "
                        "Say who should see it: --space NAME")
    return here or "everyone"


def _share(session, state: dict, memory, space: str | None) -> dict:
    space = target(state, memory, space)
    body, old = payload(session, memory), link(memory) or {}
    sid = next((s["id"] for s in state["spaces"] if s["name"] == space), None)
    if sid is None:
        raise TeamError(f"You are in no space called {space}.", "no_space")
    if old and not old.get("own"):
        # My note stood for a colleague's. From now on it is one of its own, or
        # confirms again; theirs may have to come as a copy: read that space again.
        state["cursors"].pop(old.get("space"), None)
        _save(state)
    again = old.get("own") and old.get("space") == sid and not old.get("retired")
    try:
        if again and not old.get("pending"):
            reply = call(state, "PUT", f"/v1/notes/{_quote(old['id'])}", {"note": body})
            reply.update(existing=False, own=True, updated=True)
        else:
            nid = old["id"] if again else uuid.uuid4().hex
            before = memory.context
            # Written down first: if the reply gets lost, the next sync still
            # recognises the note as this one.
            _relink(memory, {"id": nid, "space": sid, "own": True, "pending": True,
                             "sent": _sha(body), "author": state["me"]["name"], "confirmed": 0})
            session.commit()
            try:
                reply = call(state, "POST", "/v1/notes", {"space": space, "note": body, "id": nid})
            except TeamError as exc:
                if exc.status and exc.status < 500:  # surely not stored
                    memory.context = before
                    session.commit()
                raise
    except TeamError:
        session.rollback()
        raise
    twin = _linked(session).get(reply["id"])
    if twin is not None and twin.id != memory.id:
        if is_copy(twin):
            _drop(session, twin)  # my own note takes the copy's place
        else:
            _relink(twin, None)  # the same text recorded twice here
    own = bool(reply.get("own"))
    _relink(memory, {"id": reply["id"], "space": sid, "rev": 0,
                     # The server may have cleaned the text: its version and mine.
                     "sha": _sha(reply["body"]), "sent": _sha(body),
                     "author": state["me"]["name"] if own else "",
                     "confirmed": old.get("confirmed", 0) if again else 0,
                     **({"own": True} if own else {})})
    session.commit()
    if not own:
        state["stand_ins"] = _stand_ins(session)
        _save(state)
    reply["space"] = space
    return reply


def share(session, memory, space: str | None = None) -> dict:
    with _locked():
        state = _state()
        if space and space not in {s["name"] for s in state["spaces"]}:
            state = _refresh(session, state)
        return _share(session, state, memory, space)


def note_action(session, memory, action: str, **body) -> dict:
    """``retire`` / ``confirm`` / ``erase`` the note behind a local row."""
    note = link(memory)
    if not note:
        raise TeamError("This note is not shared with the team.")
    path = f"/v1/notes/{_quote(note['id'])}"
    if action == "erase":
        return call(_state(), "DELETE", path)
    return call(_state(), "POST", f"{path}/{action}", body)


def set_auto(session, project, space: str | None) -> None:
    """Share what gets recorded in this project from now on: decisions,
    warnings and lessons."""
    with _locked():
        state = _state()
        auto = dict(state.get("auto") or {})
        if space is None:
            auto.pop(project.id, None)
        else:
            if space not in {s["name"] for s in state["spaces"]}:
                raise TeamError(f"You are in no space called {space}.")
            auto[project.id] = {"space": space, "name": project.name,
                                "since": datetime.now(timezone.utc).isoformat()}
        state["auto"] = auto
        _save(state)


def project_notes(session, project_id: str, since: str = "") -> list:
    """A project's notes that never were in the team, oldest first."""
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory, ProjectMemory
    from memee.storage.staging import active_memories

    q = active_brain(active_memories(session.query(Memory))).join(
        ProjectMemory, ProjectMemory.memory_id == Memory.id
    ).filter(ProjectMemory.project_id == project_id, Memory.deprecated_at.is_(None),
             Memory.type.in_(AUTO_TYPES),
             (Memory.scope.is_(None)) | (Memory.scope != "team"))
    if since:
        q = q.filter(Memory.created_at >= datetime.fromisoformat(since))
    out = []
    for m in q.order_by(Memory.created_at):
        ctx = m.context if isinstance(m.context, dict) else {}
        note = link(m)
        if (note and not note.get("pending")) or ctx.get("team_refused") or ctx.get("team_withdrawn"):
            continue
        # A note about two projects may tell this team about the other one.
        if len(m.projects or []) == 1:
            out.append(m)
    return out


def _auto_share(session, state: dict) -> int:
    done = 0
    for pid, rule in (state.get("auto") or {}).items():
        sid = next((s["id"] for s in state["spaces"] if s["name"] == rule["space"]), None)
        if sid is None:
            continue
        for m in project_notes(session, pid, rule["since"]):
            if (m.context or {}).get("home_project") != pid:
                continue
            if (link(m) or {}).get("space", sid) != sid:
                continue  # its owner was sending it to someone else
            try:
                _share(session, state, m, rule["space"])
                done += 1
            except TeamError as exc:
                if exc.code == "no_space":
                    break
                if exc.code == "offline" or exc.status in (401, 402, 403) or exc.status >= 500:
                    logger.warning("team: automatic sharing stopped: %s", exc)
                    return done
                # This note cannot go; the others can.
                m.context = {**(m.context or {}), "team_refused": str(exc)[:200]}
                session.commit()
    return done


# ── syncing ──


def _uses(session, state: dict) -> list[dict]:
    """Days on which a colleague's note provably helped here. No conversation,
    prompt or project goes with it."""
    from memee.engine.layer_stats import PROVEN_KINDS, _usage_rows

    since = datetime.now(timezone.utc) - timedelta(days=30)
    if state.get("last_sync"):
        since = max(since, _when(state["last_sync"]) - timedelta(days=1))
    notes = {m.id: nid for nid, m in _linked(session).items() if is_copy(m)}
    seen = {(notes[mid], f"{ts:%Y-%m-%d}")
            for kind, mid, ts, _, _ in _usage_rows(session, since.replace(tzinfo=None))
            if kind in PROVEN_KINDS and mid in notes}
    return [{"note_id": n, "day": d} for n, d in sorted(seen)][:500]


def _refresh(session, state: dict, uses: list | None = None, stats: dict | None = None) -> dict:
    seen: dict[str, set] = {}  # spaces read from the start: the notes that exist there
    _check_stand_ins(session, state)
    cursors = dict(state["cursors"])
    while True:
        reply = call(state, "POST", "/v1/sync", {"cursors": cursors, "uses": uses or []})
        if reply.get("server_id") != state["server_id"]:
            raise TeamError("This address now belongs to another team server. Nothing was changed.")
        try:
            got = _apply(session, reply)
            for sid in reply["from_start"]:
                seen.setdefault(sid, set())
            for note in reply["notes"]:
                if note["space"] in seen:
                    seen[note["space"]].add(note["id"])
            if not reply.get("more"):
                got["removed"] += _forget_missing(session, seen)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            session.rollback()
            raise TeamError("The team server sent something this Memee does not understand. "
                            "One of them may need an update.") from exc
        for k, v in got.items():
            if stats is not None:
                stats[k] = stats.get(k, 0) + v
        cursors = reply["cursors"]
        # A space read from its start counts as read only when it is complete.
        state.update(cursors={k: v for k, v in cursors.items()
                              if k not in seen or not reply.get("more")}, spaces=reply["spaces"], me=reply["me"],
                     org=reply["org"], stand_ins=_stand_ins(session))
        _save(state)
        uses = []
        if not reply.get("more"):
            return state


def sync(session) -> dict:
    """Send what is due, fetch what changed."""
    with _locked():
        state = _state()
        stats: dict = {"shared": 0}
        try:
            state = _refresh(session, state, _uses(session, state), stats)
            stats["shared"] = _auto_share(session, state)
        except TeamError as exc:
            if exc.code == "removed":
                gone = forget_team(session)
                raise TeamError(f"You are no longer in this team. {gone} team notes were "
                                "removed from this computer; your own stay.", "removed") from exc
            state["last_error"] = str(exc)
            _save(state)
            raise
        state.pop("last_error", None)
        state["last_sync"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _save(state)
    if stats.get("new") or stats.get("changed"):
        _embed(session)
    return stats


def _forget_missing(session, seen: dict[str, set]) -> int:
    """After reading a space whole: notes the server no longer knows (it was
    restored from a backup). Own ones wait to be shared again."""
    gone = 0
    for nid, m in _linked(session).items():
        note = link(m)
        if note.get("space") not in seen or nid in seen[note["space"]]:
            continue
        if note.get("own"):
            _relink(m, {**note, "pending": True})
        else:
            gone += _drop(session, m)
    session.commit()
    return gone


def _embed(session) -> None:
    """New notes can be found by meaning at once, where that is installed."""
    from importlib.util import find_spec

    if find_spec("sentence_transformers") is None:
        return
    try:
        from memee.engine.dream import _backfill_embeddings

        _backfill_embeddings(session)
        session.commit()
    except Exception as exc:
        session.rollback()
        logger.warning("team: notes not embedded: %s", type(exc).__name__)


def sync_soon() -> bool:
    """Start a sync in the background when the last try is old enough. Called
    on the way to a briefing, so it must cost nothing and never raise."""
    try:
        path = state_path()
        if not path.exists():
            return False
        tick = path.with_name("team.tick")
        if tick.exists() and time.time() - tick.stat().st_mtime < SYNC_EVERY:
            return False
        tick.touch()
        from memee.config import settings

        subprocess.Popen(
            [sys.executable, "-c", "from memee.cli import cli; cli(['team', 'sync', '--quiet'])"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, env={**os.environ, "MEMEE_DB_PATH": str(settings.db_path)})
        return True
    except Exception:
        return False
