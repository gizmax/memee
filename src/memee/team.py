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
import re
import secrets
import ssl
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
EMBED_SECONDS = 600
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
    if now := note.get("replaced_by"):
        out.append(f"now holds: {now}")
    return " ".join(", ".join(out).split())


def opposite(memory) -> str:
    """Who says something else, and what, for a note in conflict with a
    colleague's. ``""`` when the conflict is only between your own notes."""
    from sqlalchemy.orm import object_session

    from memee.storage.models import Memory, MemoryConnection

    session = object_session(memory)
    if session is None or not getattr(memory, "has_conflict", False):
        return ""
    for edge in session.query(MemoryConnection).filter(
            MemoryConnection.relationship_type == "contradicts",
            (MemoryConnection.source_id == memory.id) | (MemoryConnection.target_id == memory.id)):
        other = session.get(
            Memory, edge.target_id if edge.source_id == memory.id else edge.source_id)
        if other is None or not _holds(other) or not (is_copy(memory) or is_copy(other)):
            continue
        who = (link(other) or {}).get("author") or "a colleague" if is_copy(other) else "you"
        return " ".join(f"⚠ {who} {'say' if who == 'you' else 'says'} otherwise: "
                        f"{other.title} [mem:{other.id[:8]}]".split())
    return ""


def _holds(memory) -> bool:
    from memee.engine.supersede import out_of_circulation
    from memee.storage.staging import is_staged

    return (memory.deprecated_at is None and memory.maturity != "deprecated"
            and not out_of_circulation(memory) and not is_staged(memory))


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


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _save(state: dict) -> None:
    _write_private(state_path(), state)


def _write_private(path: Path, state: dict) -> None:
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


def is_local(url: str) -> bool:
    """Whether the address means this computer."""
    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url: str, insecure: bool = False) -> str:
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
        raise TeamError("The address must look like https://team.example.com")
    if parts.scheme == "http" and not is_local(url.strip()) and not insecure:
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
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, ssl.SSLCertVerificationError):
            why = (f"Its certificate is not trusted here: {reason.verify_message}. Ask the "
                   "person who runs the server.")
        elif isinstance(reason, ssl.SSLError):
            why = "It does not speak HTTPS there. Check the address."
        else:
            why = f"{getattr(reason, 'strerror', None) or type(reason).__name__}: {state['url']}"
        raise TeamError(f"The team server does not answer. {why}", "offline") from exc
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
    url, code = check_url(url, insecure), code.strip()
    # An invitation works once. If the reply gets lost, the same key lets the
    # same computer ask again.
    waiting = state_path().with_name("team-join.json")
    try:
        half = json.loads(waiting.read_text())
    except (OSError, ValueError):
        half = {}
    if half.get("code") != _digest(code):
        half = {"code": _digest(code), "key": secrets.token_urlsafe(32)}
        _write_private(waiting, half)
    try:
        reply = call({"url": url}, "POST", "/v1/join", {"code": code, "key": half["key"]})
    except TeamError as exc:
        if exc.status and exc.status < 500:
            waiting.unlink(missing_ok=True)
        raise
    state = {"url": url, "token": reply["token"], "server_id": reply["server_id"],
             "org": reply["org"], "me": reply["me"], "spaces": reply["spaces"],
             "cursors": {}, "auto": {}, "brain": current_brain_id() or "default"}
    _save(state)
    waiting.unlink(missing_ok=True)
    return state


def move(session, url: str, insecure: bool = False) -> dict:
    """The same team at a new address."""
    url = check_url(url, insecure)
    with _locked():
        state = _state()
        there = call({"url": url}, "GET", "/v1/health")
        # Asked first, so that the sign-in goes to no stranger by a typing error.
        if there.get("server_id") != state["server_id"]:
            raise TeamError("There is another team server, or an older one, at this address. "
                            "Nothing was changed.")
        state["url"] = url
        state.pop("last_error", None)
        _save(state)
        return state


def forget_team(session) -> int:
    """Remove the copies and the links. Your own notes stay as they are."""
    gone = 0
    for m in _linked(session).values():
        gone += _drop(session, m)
    session.commit()
    state_path().unlink(missing_ok=True)
    return gone


def leave(session, offline: bool = False) -> int:
    with _locked():
        state = _state()
        if offline:
            return forget_team(session)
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


def _row_of(session, note_id: str):
    """The local row of one note."""
    from sqlalchemy import String, cast

    from memee.storage.brains import active_brain
    from memee.storage.models import Memory

    rows = active_brain(session.query(Memory)).filter(
        cast(Memory.context, String).contains(note_id))
    return next((m for m in rows if (link(m) or {}).get("id") == note_id), None)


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


def _approved(body: dict) -> str:
    """The mark of everything a reader gets, not only title and text: what
    its owner saw and agreed to send."""
    return hashlib.sha256(json.dumps(
        {k: sorted(v) if k == "tags" else v for k, v in body.items() if v and k != "repo"},
        sort_keys=True).encode()).hexdigest()[:16]


def changed(session, memory) -> bool:
    """Whether my shared note differs from what I agreed to send."""
    return _approved(payload(session, memory)) != (link(memory) or {}).get("sent")


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _write_copy(session, memory, note: dict):
    """Create or update the local row of ``note``: a copy of a colleague's, or
    my own one that this computer lost."""
    from memee.engine.quality_gate import _assess_quality
    from memee.engine.tag_index import sync_memory_tags
    from memee.storage.models import AntiPattern, Decision, Memory, MemoryConnection

    body, new = note["body"], memory is None
    if body["type"] not in NOTE_TYPES or not all(
            isinstance(body[k], str) and body[k] for k in ("title", "content")):
        raise ValueError("not a note")
    tags = [t for t in body.get("tags") or [] if isinstance(t, str)]
    if body.get("project") and body["project"] not in tags and not note.get("own"):
        tags.append(body["project"])
    if new:
        memory = Memory(scope="personal" if note.get("own") else "team",
                        source_type="human", sensitivity="internal",
                        source_agent=f"team:{note['author']}"[:255],
                        created_at=_when(note["created_at"]))
        session.add(memory)
    else:  # what contradicted the old text need not contradict the new one
        session.query(MemoryConnection).filter(
            MemoryConnection.relationship_type == "contradicts",
            (MemoryConnection.source_id == memory.id)
            | (MemoryConnection.target_id == memory.id)).delete(synchronize_session=False)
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
    sync_memory_tags(session, memory)
    return memory


def _link_projects(session, state: dict) -> None:
    """File colleagues' notes under this computer's projects. Done at every
    sync: a project may have been added, or told apart, after its notes came.

    Two projects are one when they are checkouts of one repository. Without a
    repository on both sides the name decides, unless its owner said no
    (``memee team separate``)."""
    from memee.storage.models import Project, ProjectAlias, ProjectMemory
    from memee.storage.projects import _rank_same_name, normalize_name, repo_key

    wanted: dict[tuple, list] = {}
    for m in _linked(session).values():
        note = link(m)
        if note.get("project") and (is_copy(m) or not m.projects):
            wanted.setdefault((note["project"], note.get("repo") or ""), []).append(m)
    if not wanted:
        return
    apart = set(state.get("apart") or [])
    projects = [p for p in session.query(Project) if p.id not in apart]
    keys = {p.id: repo_key(p.path) for p in projects}
    names: dict[str, set] = {p.id: {normalize_name(p.name)} for p in projects}
    for alias in session.query(ProjectAlias):
        names.get(alias.project_id, set()).add(normalize_name(alias.alias))
    for (name, key), notes in wanted.items():
        mine = [p for p in projects if key and keys[p.id] == key] or [
            p for p in projects
            if normalize_name(name) in names[p.id] and not (key and keys[p.id])]
        home = max(mine, key=lambda p: _rank_same_name(session, p)).id if mine else None
        for m in notes:
            have = {pm.project_id for pm in m.projects}
            if have == ({home} if home else set()):
                continue
            for pm in list(m.projects):
                session.delete(pm)
            session.flush()
            if home:
                session.add(ProjectMemory(project_id=home, memory_id=m.id))
            session.flush()
            session.expire(m, ["projects"])
    session.commit()


def _conflicts(session) -> int:
    """Mark where a colleague's note and another one here say the opposite, or
    give another number for the same thing. Both stay; readers see both."""
    from collections import Counter

    from memee.engine.quality_gate import _forbids, _normalize_title
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory, MemoryConnection

    live = [m for m in active_brain(session.query(Memory)) if _holds(m) and m.realm != "personal"]
    ids = {m.id for m in live}
    edges = {}
    for e in session.query(MemoryConnection).filter_by(relationship_type="contradicts"):
        edges.setdefault(e.source_id, set()).add(e.target_id)
        edges.setdefault(e.target_id, set()).add(e.source_id)
    for m in live:  # the other side was retired, changed or taken away
        if m.has_conflict and not edges.get(m.id, set()) & ids:
            m.has_conflict = False

    # Only an opposite rule or a title with a number can match, so a note is
    # compared with those alone: a big team has thousands of titles.
    words, numbers, forbids = {}, {}, {}
    ruled: dict[bool, dict[str, list]] = {True: {}, False: {}}
    counting: dict[str, list] = {}
    for m in live:
        every = set(_normalize_title(m.title).split())
        numbers[m.id] = set(re.findall(r"\d+(?:[.,]\d+)*", m.title or ""))
        words[m.id] = {w for w in every if not any(c.isdigit() for c in w)}
        forbids[m.id] = _forbids(m.title)
        for w in words[m.id]:
            ruled[forbids[m.id]].setdefault(w, []).append(m.id)
            if numbers[m.id]:
                counting.setdefault(w, []).append(m.id)
    rows = {m.id: m for m in live}
    new = 0
    for m in live:
        if not is_copy(m) or len(words[m.id]) < 2:
            continue
        mine, found = words[m.id], set()
        opposite_rules = ruled[not forbids[m.id]]
        for oid, n in Counter(o for w in mine for o in opposite_rules.get(w, ())).items():
            if n / (len(mine) + len(words[oid]) - n) >= 0.5:
                found.add(oid)
        if numbers[m.id]:
            for oid, n in Counter(o for w in mine for o in counting.get(w, ())).items():
                least = min(len(mine), len(words[oid]))
                if least >= 3 and n / least >= 0.8 and numbers[m.id].isdisjoint(numbers[oid]):
                    found.add(oid)
        for oid in found - edges.get(m.id, set()) - {m.id}:
            other = rows[oid]
            if (link(m).get("project") and other.projects and m.projects and
                     {p.project_id for p in m.projects}.isdisjoint(
                         p.project_id for p in other.projects)):
                continue
            session.add(MemoryConnection(source_id=m.id, target_id=oid,
                                         relationship_type="contradicts", strength=0.6))
            edges.setdefault(m.id, set()).add(oid)
            edges.setdefault(oid, set()).add(m.id)
            m.has_conflict = other.has_conflict = True
            new += 1
    session.commit()
    return new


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
    return ((mine == sha or bool(sent) and _sendable(None, memory) == sent) and memory.deprecated_at is None
            and memory.realm != "personal" and not out_of_circulation(memory))


def _withdrawn(session) -> dict:
    """(title, space) → my notes that were in a team's space and are not now."""
    from sqlalchemy import String, cast

    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.staging import active_memories

    out: dict[tuple, list] = {}
    for m in active_brain(active_memories(session.query(Memory))).filter(
            cast(Memory.context, String).like('%"team_withdrawn"%'),
            (Memory.scope.is_(None)) | (Memory.scope != "team")):
        if not link(m):
            out.setdefault((m.title, m.context.get("team_withdrawn")), []).append(m)
    return out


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


def _unshared(session, sha: str):
    """My note with this text that is not linked to the team."""
    from memee.storage.brains import active_brain
    from memee.storage.models import Memory
    from memee.storage.staging import active_memories

    return next((m for m in active_brain(active_memories(session.query(Memory))).filter(
        (Memory.scope.is_(None)) | (Memory.scope != "team"), Memory.deprecated_at.is_(None))
        if not link(m) and _stands_in(m, sha)), None)


def _sendable(session, memory) -> str:
    """The mark of the text a share would send now, ``""`` when none would."""
    try:
        return _approved(payload(session, memory))
    except TeamError:
        return ""


def _older(note: dict, mine: dict) -> bool:
    """Whether the server holds an earlier version than the one in ``mine``: it
    was restored from a backup."""
    rev, had = note["rev"], mine.get("rev") or 0
    return rev < had or (rev == had and note["updated_at"] < (mine.get("at") or ""))


def _apply(session, reply: dict, lost: bool = False, whole=()) -> dict:
    """Bring the local copies in line with one page of changes. ``lost``: this
    computer's database is older than its last sync. Only then may a text from
    the server replace the one in my own note. ``whole``: spaces read from
    their start, where my own notes this computer lacks come back."""
    from memee.storage.audit import ACTION_DEPRECATE, log_event
    from memee.storage.models import MaturityLevel

    stats = {"new": 0, "changed": 0, "retired": 0, "removed": 0}
    replaced: list[tuple] = []
    rows, before = _linked(session), _withdrawn(session)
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
        for key, value in (("project", body.get("project")), ("repo", body.get("repo"))):
            if value:
                fresh[key] = str(value)
        if note.get("own"):
            fresh["own"] = True
        if old.get("sent"):
            fresh["sent"] = old["sent"]
        if m is None:
            m = next((x for x in before.get((body["title"], note["space"]), ())
                      if not link(x) and _stands_in(x, sha)), None)
            if m is not None:
                old = {"confirmed": fresh["confirmed"]}
                if note.get("own"):
                    fresh["sent"] = _sendable(session, m)
        if m is None and note.get("own"):
            m = _unshared(session, sha) if lost else None
            if m is not None:  # it was shared after the backup of memee.db
                old = {"confirmed": fresh["confirmed"]}
                fresh["sent"] = _sendable(session, m)
            elif not lost and note["space"] not in whole:
                continue  # I deleted it here for good
        if m is not None and not is_copy(m) and old.get("own"):
            there = _approved(body)
            if old.get("pending") and old.get("sent") != there:
                fresh["pending"] = True  # a newer text was approved and did not arrive yet
            elif _sendable(session, m) == there:
                fresh["sent"] = there  # it arrived, its reply did not
        if m is not None and not is_copy(m) and old.get("own") and old.get("sha") not in (None, sha):
            if _older(note, old):  # the server lost my last version: send it again
                _relink(m, {**old, "pending": True})
                continue
            # This computer lost my newer text, and nothing was changed here since.
            if lost and _sendable(session, m) == old.get("sent"):
                m = _write_copy(session, m, note)
                fresh["sent"] = _sendable(session, m)
                stats["changed"] += 1
        # All three: a restored server counts versions again from an older one.
        if m is None or (is_copy(m) and (old.get("rev"), old.get("sha"), old.get("at"))
                         != (note["rev"], sha, note["updated_at"])):
            stats["new" if m is None else "changed"] += 1
            m = _write_copy(session, m, note)
            if note.get("own"):
                fresh["sent"] = _sendable(session, m)
        if retired:
            why = f": {retired['reason']}" if retired.get("reason") else ""
            fresh["retired"] = f"{retired.get('by') or 'an admin'}{why}"
            if retired.get("replaced_by"):
                replaced.append((m, retired["replaced_by"], fresh))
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
    for m, nid, fresh in replaced:
        if (now := rows.get(nid)) is not None:
            _relink(m, {**fresh, "replaced_by": f"{now.title} [mem:{now.id[:8]}]"})
    session.commit()
    return stats


# ── sharing ──


def payload(session, memory) -> dict:
    """What would be sent, or a :class:`TeamError` saying why nothing is."""
    from memee.engine.scope import SCOPE_CROSS, scope_label
    from memee.engine.supersede import out_of_circulation
    from memee.redaction import classify_sensitivity, redact_secrets
    from memee.storage.projects import repo_key
    from memee.storage.realms import is_hard_blocked
    from memee.storage.staging import is_staged

    if is_copy(memory):
        raise TeamError("This note came from the team.")
    if is_staged(memory):
        raise TeamError("This note waits for review. Keep it first: memee stage commit")
    if memory.deprecated_at is not None or out_of_circulation(memory):
        raise TeamError("This note is retired or replaced.")
    if memory.realm == "personal":
        raise TeamError("This note is personal and stays here. If it is about work after all, "
                        f"share it with: memee team share {memory.id[:8]} --work")
    projects = [pm.project for pm in memory.projects or [] if pm.project is not None]
    # A note of mine that came back from the server names a project this
    # computer may not have.
    came = link(memory) or {}
    general = scope_label(memory) == SCOPE_CROSS or not (projects or came.get("project"))
    body = {
        "type": memory.type, "title": (memory.title or "")[:300], "content": memory.content or "",
        # Housekeeping marks of this Memee mean nothing elsewhere.
        "tags": [t for t in memory.tags or [] if t not in ("needs-review", "ineffective-warning")][:20],
        "project": "" if general else projects[0].name if projects else came["project"],
        "repo": "" if general else repo_key(projects[0].path) if projects
        else came.get("repo") or "",
        "applies_to": "general" if general else "project",
    }
    if memory.anti_pattern is not None:
        ap = memory.anti_pattern
        body.update(severity=ap.severity, trigger=ap.trigger or "",
                    consequence=ap.consequence or "", alternative=ap.alternative or "")
    if memory.decision is not None:
        body["chosen"] = memory.decision.chosen or ""
    whole = "\n".join([*(v for k, v in body.items() if isinstance(v, str) and k != "repo"),
                       *body["tags"]])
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
        if space not in {s["name"] for s in state["spaces"]}:
            raise TeamError(f"You are in no space called {space}. Yours are: "
                            f"{', '.join(s['name'] for s in state['spaces'])}.", "no_space")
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
        reply = None
        if again and not old.get("pending"):
            try:
                reply = call(state, "PUT", f"/v1/notes/{_quote(old['id'])}", {"note": body})
                reply.update(existing=False, own=True, updated=True)
            except TeamError as exc:
                if exc.code != "no_note":
                    raise  # else the server was restored from before this note: add it again
        if reply is None:
            nid = old["id"] if again else uuid.uuid4().hex
            before = memory.context
            # Written down first: if the reply gets lost, the next sync still
            # recognises the note as this one.
            _relink(memory, {"id": nid, "space": sid, "own": True, "pending": True,
                             "sent": _approved(body), "author": state["me"]["name"],
                             "confirmed": 0})
            session.commit()
            try:
                reply = call(state, "POST", "/v1/notes", {"space": space, "note": body, "id": nid})
            except TeamError as exc:
                if exc.code == "gone":  # withdrawn there; stays so until its owner says
                    _relink(memory, None)
                    session.commit()
                elif exc.status and exc.status < 500:  # surely not stored
                    memory.context = before
                    session.commit()
                raise
    except TeamError:
        session.rollback()
        raise
    twin = _row_of(session, reply["id"])
    if twin is not None and twin.id != memory.id:
        if is_copy(twin):
            _drop(session, twin)  # my own note takes the copy's place
        else:
            _relink(twin, None)  # the same text recorded twice here
    own = bool(reply.get("own"))
    _relink(memory, {"id": reply["id"], "space": sid, "rev": reply.get("rev") or 0,
                     "at": reply.get("updated_at") or "",
                     **{k: body[k] for k in ("project", "repo") if body[k]},
                     # The server may have cleaned the text: its version and mine.
                     "sha": _sha(reply["body"]), "sent": _approved(body),
                     "author": state["me"]["name"] if own else "",
                     "confirmed": old.get("confirmed", 0) if again else 0,
                     **({"own": True} if own else {})})
    session.commit()
    if not own:
        state["stand_ins"] = _stand_ins(session)
    if reply.get("change"):
        # If the server does not know this change later, it was restored from a
        # backup, and everything has to be compared.
        state.setdefault("heads", {})[sid] = reply["change"]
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


def retire(session, memory, reason: str = "", new=None, keep: bool = False) -> None:
    """Tell the team that a note no longer holds. My own then stops holding
    here too, unless ``keep``."""
    from memee.engine.lifecycle import deprecate_memory
    from memee.engine.supersede import mark

    newer = link(new) if new is not None else None
    if new is not None and not newer:
        raise TeamError("The newer note is not shared yet. Share it first.")
    note_action(session, memory, "retire", reason=reason,
                replaced_by=newer["id"] if newer else None)
    if is_copy(memory) or keep:
        return
    if new is not None:
        mark(session, new, memory, actor="team")
        session.commit()
    elif memory.deprecated_at is None:
        deprecate_memory(session, memory, f"Retired in the team: {reason}".rstrip(": "))


def edit(session, memory, title: str = "", content: str = "") -> None:
    """Put another text into my note. ``share`` then sends it."""
    if is_copy(memory):
        raise TeamError(f"Only {(link(memory) or {}).get('author') or 'its author'} can change "
                        "this note. You can record your own, or ask an admin to retire it.")
    memory.title, memory.content = title or memory.title, content or memory.content
    memory.embedding, memory.summary = None, None
    ctx = dict(memory.context) if isinstance(memory.context, dict) else {}
    for key in ("outdated", "currency", "gloss"):
        ctx.pop(key, None)
    memory.context = ctx
    session.commit()


def _carry_over(session, state: dict) -> int:
    """What its owner replaced here stops holding for colleagues too, once they
    have the note that replaced it."""
    from memee.engine.supersede import superseded_by
    from memee.storage.models import Memory

    done = 0
    for m in _linked(session).values():
        note, new_id = link(m), superseded_by(m)
        if is_copy(m) or not note.get("own") or note.get("retired") or note.get("pending") \
                or not new_id:
            continue
        newer = link(session.get(Memory, new_id)) or {}
        if newer.get("space") != note["space"] or newer.get("pending") or newer.get("retired"):
            continue
        try:
            call(state, "POST", f"/v1/notes/{_quote(note['id'])}/retire",
                 {"reason": "Replaced by a newer note", "replaced_by": newer["id"]})
        except TeamError as exc:
            if exc.code == "offline" or exc.status >= 500:
                raise
            logger.info("team: %s was not retired: %s", m.id[:8], exc)
            continue
        _relink(m, None)
        session.commit()
        done += 1
    return done


def _send_again(session, state: dict) -> int:
    """Notes of mine that were shared and the server does not have: it was
    restored from a backup, or a reply got lost. Only the text already approved
    goes by itself; a changed one waits in ``memee team status``."""
    done = 0
    for m in _linked(session).values():
        note = link(m)
        if not note.get("own") or not note.get("pending") or note.get("retired"):
            continue
        name = _space_name(state, note.get("space"))
        try:
            if name and _sendable(session, m) == note.get("sent"):
                _share(session, state, m, name)
                done += 1
        except TeamError as exc:
            if exc.code == "offline" or exc.status >= 500:
                raise
            logger.info("team: %s waits: %s", m.id[:8], exc)
    return done


def separate(session, project, apart: bool = True) -> None:
    """Say that this project is not the team's project of the same name."""
    with _locked():
        state = _state()
        ids = set(state.get("apart") or []) - {project.id}
        state["apart"] = sorted(ids | {project.id} if apart else ids)
        _save(state)
        _link_projects(session, state)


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
    if state.get("last_sync") and _when(state["last_sync"]) <= datetime.now(timezone.utc):
        since = max(since, _when(state["last_sync"]) - timedelta(days=1))
    notes = {m.id: nid for nid, m in _linked(session).items() if is_copy(m)}
    seen = {(notes[mid], f"{ts:%Y-%m-%d}")
            for kind, mid, ts, _, _ in _usage_rows(session, since.replace(tzinfo=None))
            if kind in PROVEN_KINDS and mid in notes}
    return [{"note_id": n, "day": d} for n, d in sorted(seen)][:500]


def _refresh(session, state: dict, uses: list | None = None, stats: dict | None = None) -> dict:
    seen: dict[str, set] = {}  # spaces read from the start: the notes that exist there
    lost = _mark(session) not in (state.get("mark", 0), state.get("next_mark"))
    if lost:
        # memee.db is older than team.json (restored, or a new one): read it all.
        # It may have forgotten that a note was erased in the team, so nothing
        # recorded until now is shared by itself.
        state["cursors"] = {}
        now = datetime.now(timezone.utc).isoformat()
        for rule in (state.get("auto") or {}).values():
            rule["since"] = now
    _check_stand_ins(session, state)
    cursors, heads = dict(state["cursors"]), state.get("heads") or {}
    while True:
        reply = call(state, "POST", "/v1/sync", {"cursors": cursors, "uses": uses or [],
                                                 "heads": heads})
        heads = {}  # once: an unknown one starts the reading over
        if reply.get("server_id") != state["server_id"]:
            raise TeamError("This address now belongs to another team server. Nothing was changed.")
        try:
            for sid in reply["from_start"]:
                seen.setdefault(sid, set())
            got = _apply(session, reply, lost, seen)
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
        # A recovery counts only when it is complete.
        if not reply.get("more") if lost else reply["notes"]:
            # Named before it is written, so a crash in between is no loss.
            state["next_mark"] = secrets.randbelow(2**31 - 1) + 1
            _save(state)
            state["mark"] = _mark(session, state["next_mark"])
            session.commit()
        # A space read from its start counts as read only when it is complete.
        state.update(cursors={k: v for k, v in cursors.items()
                              if k not in seen or not reply.get("more")},
                     spaces=reply["spaces"], me=reply["me"], org=reply["org"],
                     stand_ins=_stand_ins(session))
        if not reply.get("more"):
            state["heads"] = {}
        _save(state)
        uses = []
        if not reply.get("more"):
            return state


def _mark(session, value: int = 0) -> int:
    """A number in memee.db itself that says up to which sync it is. It goes
    with the file into every backup, unlike ``team.json``."""
    from sqlalchemy import text

    if session.get_bind().dialect.name != "sqlite":
        return 0
    if value:
        session.execute(text(f"PRAGMA application_id = {int(value)}"))
        return value
    return int(session.execute(text("PRAGMA application_id")).scalar() or 0)


def sync(session) -> dict:
    """Send what is due, fetch what changed."""
    with _locked():
        state = _state()
        stats: dict = {"shared": 0}
        try:
            state = _refresh(session, state, _uses(session, state), stats)
            stats["sent again"] = _send_again(session, state)
            stats["shared"] = _auto_share(session, state)
            stats["replaced"] = _carry_over(session, state)
            _link_projects(session, state)
            stats["in conflict"] = _conflicts(session)
        except TeamError as exc:
            if exc.code == "removed":
                gone = forget_team(session)
                raise TeamError(f"You are no longer in this team. {gone} team notes were "
                                "removed from this computer; your own stay.", "removed") from exc
            state["last_error"] = str(exc)
            _save(state)
            raise
        except Exception as exc:
            # It usually runs in the background: ``status`` is where it shows.
            session.rollback()
            state["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
            _save(state)
            raise
        state.pop("last_error", None)
        state["last_sync"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _save(state)
    if _unread(session):
        _embed(session)
    return stats


def _unread(session) -> bool:
    """Whether some colleague's note cannot be found by meaning yet."""
    from memee.storage.models import Memory

    return session.query(Memory.id).filter(
        Memory.scope == "team", Memory.embedding.is_(None),
        Memory.deprecated_at.is_(None)).first() is not None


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

        stop = time.monotonic() + EMBED_SECONDS
        while _unread(session) and time.monotonic() < stop:
            if not _backfill_embeddings(session)["embedded"]:
                break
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
        if tick.exists() and 0 <= time.time() - tick.stat().st_mtime < SYNC_EVERY:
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
