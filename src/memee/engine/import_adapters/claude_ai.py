"""claude.ai puller — capture conversations without the model's cooperation.

Claude Desktop has Memee wired as an MCP server, but the model there never
calls it, and Desktop caches no message bodies locally: the conversations
live server-side at claude.ai. The only way to get them into Memee is to
*pull* them. This module is that puller — an **Inbox source**: everything it
brings in lands in the **staging pen** (never live) so the operator reviews
it with ``memee stage list`` / ``memee stage commit``.

Design
------

* **Opt-in, cookie-based.** The credential is the claude.ai ``sessionKey``
  cookie, resolved from ``MEMEE_CLAUDE_SESSION_KEY`` or a macOS Keychain
  item the operator created themselves (service ``memee.claude-ai``,
  account ``sessionKey``). This module never reads Claude Desktop's or a
  browser's cookie store — the operator copies the cookie in on purpose.
  No key → the source is simply *not configured*; that is a message, not
  an error.
* **Unofficial API, defensive client.** ``claude.ai/api`` is undocumented
  and drifts. Every non-2xx becomes a :class:`ClaudeAiError` carrying the
  HTTP status; JSON of an unexpected shape is unwrapped where plausible and
  otherwise skipped, never raised through to a traceback.
* **Incremental.** A cursor file (``<db dir>/sync-claude-ai.json``, next to
  ``memee.db``) remembers ``{conversation_uuid: updated_at}`` per org; only
  conversations whose ``updated_at`` moved are fetched. Conversations
  touched in the last ten minutes are skipped — they are still being
  written and will be picked up whole on the next run.
* **Reuses the import pipeline.** Pulled conversations are normalised into
  the exact JSON shape a Claude *data export* uses and handed to
  :func:`memee.engine.import_history.run_import` with ``source="claude-ai"``
  and ``commit=True`` — the same staging write path, hard blocklist, PII
  redaction and quality gate as ``memee import claude``. Provenance is
  ``source_agent=import:claude-ai``, so ``memee forget --source
  import:claude-ai --purge`` rolls a pull back wholesale.

The HTTP layer is one function, :func:`_fetch_json`, which tests replace.
Nothing here needs ``httpx`` — the stdlib ``urllib`` is enough for three
GETs with a cookie header.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

from memee.engine.import_history import Conversation

logger = logging.getLogger(__name__)

#: ``run_import`` source key. Provenance becomes ``import:claude-ai``.
SOURCE = "claude-ai"
#: The extra tag stamped on everything the puller mints (the pipeline's own
#: ``import:claude-ai`` tag is only added on the consolidated paths).
SOURCE_TAG = "source:claude-ai"
#: ``source_agent`` prefix for rollback (``memee forget --source …``).
SOURCE_AGENT = f"import:{SOURCE}"

SESSION_KEY_ENV = "MEMEE_CLAUDE_SESSION_KEY"
ORG_ENV = "MEMEE_CLAUDE_ORG"
MAX_ENV = "MEMEE_CLAUDE_PULL_MAX"
KEYCHAIN_SERVICE = "memee.claude-ai"
KEYCHAIN_ACCOUNT = "sessionKey"
KEYCHAIN_TIMEOUT_S = 3.0

BASE_URL = "https://claude.ai"
DEFAULT_MAX = 50
#: A conversation updated more recently than this is still being written.
RECENT_WINDOW = timedelta(minutes=10)
#: Polite pause between per-conversation fetches (seconds).
SLEEP_BETWEEN_S = 0.4
HTTP_TIMEOUT_S = 30.0
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0 Safari/537.36 memee-sync"
)

CURSOR_VERSION = 1
CURSOR_FILENAME = "sync-claude-ai.json"


class ClaudeAiError(Exception):
    """A clean, printable failure of the claude.ai client.

    ``status`` is the HTTP status when the failure was an HTTP response
    (``401``/``403`` — the cookie is expired or wrong; ``429`` — slow down),
    else ``None`` (network, JSON, timeout).
    """

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


# ── credential ─────────────────────────────────────────────────────────────


def _keychain_session_key() -> str | None:
    """The operator-created Keychain item, or ``None``.

    macOS only. Runs ``security find-generic-password`` with a hard 3 s
    timeout, stdin detached and no interactive prompt possible: a missing
    item, a locked keychain, a non-Mac host and a hung ``security`` all
    resolve to ``None``. It reads *only* the ``memee.claude-ai`` item — never
    an application's or a browser's own credential.
    """
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            [
                "security", "find-generic-password",
                "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=KEYCHAIN_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    if proc.returncode != 0:
        return None
    value = (proc.stdout or "").strip()
    return value or None


def resolve_session_key() -> str | None:
    """``MEMEE_CLAUDE_SESSION_KEY`` first, then the Keychain item, else ``None``."""
    env = (os.environ.get(SESSION_KEY_ENV) or "").strip()
    if env:
        return env
    return _keychain_session_key()


def is_configured() -> bool:
    return resolve_session_key() is not None


# ── cursor file ────────────────────────────────────────────────────────────


def cursor_path() -> Path:
    """``<db dir>/sync-claude-ai.json`` — next to ``memee.db``, honouring
    whatever ``config.settings.db_path`` currently points at."""
    from memee import config

    return Path(config.settings.db_path).parent / CURSOR_FILENAME


def _empty_cursor() -> dict[str, Any]:
    return {"version": CURSOR_VERSION, "orgs": {}, "exports": {}, "runs": {}}


def load_cursor() -> dict[str, Any]:
    """The cursor file, or an empty cursor. A corrupt file reads as empty
    (the worst case is one re-pull, which the quality gate dedups)."""
    path = cursor_path()
    if not path.exists():
        return _empty_cursor()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("claude-ai sync: cursor %s unreadable, starting fresh", path)
        return _empty_cursor()
    if not isinstance(data, dict):
        return _empty_cursor()
    base = _empty_cursor()
    for key in ("orgs", "exports", "runs"):
        val = data.get(key)
        if isinstance(val, dict):
            base[key] = val
    return base


def save_cursor(cursor: dict[str, Any]) -> None:
    path = cursor_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(cursor, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - platform dependent
        pass


def _note_run(cursor: dict[str, Any], *, ok: bool, error: str = "",
              summary: dict | None = None, kind: str = "claude-ai") -> None:
    runs = cursor.setdefault("runs", {})
    now = _now().isoformat(timespec="seconds")
    runs["last_run"] = now
    runs["last_kind"] = kind
    if ok:
        runs["last_ok"] = now
        runs["last_error"] = ""
    else:
        runs["last_error"] = error
    if summary is not None:
        runs["last_summary"] = summary


# ── HTTP (the one seam tests replace) ──────────────────────────────────────


def _headers(session_key: str) -> dict[str, str]:
    return {
        "Cookie": f"sessionKey={session_key}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "anthropic-client-platform": "web_claude_ai",
    }


def _fetch_json(url: str, session_key: str) -> Any:
    """GET ``url`` with the claude.ai cookie and parse JSON.

    Raises :class:`ClaudeAiError` for every failure mode — non-2xx (with the
    status), network trouble, timeouts, non-JSON bodies.
    """
    req = urlrequest.Request(url, headers=_headers(session_key), method="GET")
    try:
        with urlrequest.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:  # noqa: S310 - fixed https host
            status = getattr(resp, "status", 200)
            body = resp.read()
    except urlerror.HTTPError as exc:
        raise ClaudeAiError(_http_message(exc.code, url), status=exc.code) from None
    except (urlerror.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ClaudeAiError(f"claude.ai unreachable ({reason})") from None
    if not (200 <= int(status) < 300):
        raise ClaudeAiError(_http_message(int(status), url), status=int(status))
    try:
        return json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        raise ClaudeAiError(
            f"claude.ai returned a non-JSON body for {_short_url(url)} "
            "(the session may have been redirected to a login page)"
        ) from None


def _short_url(url: str) -> str:
    return urlparse.urlsplit(url).path


def _http_message(status: int, url: str) -> str:
    where = _short_url(url)
    if status in (401, 403):
        return (
            f"claude.ai rejected the session key (HTTP {status} on {where}) — "
            "the cookie has probably expired. Copy a fresh `sessionKey` from "
            "claude.ai into the Keychain item `memee.claude-ai` (or "
            f"{SESSION_KEY_ENV}) and run `memee sync claude-ai` again."
        )
    if status == 429:
        return f"claude.ai is rate-limiting (HTTP 429 on {where}) — try again later."
    return f"claude.ai answered HTTP {status} on {where}."


# ── API calls ──────────────────────────────────────────────────────────────


def _unwrap_list(payload: Any) -> list:
    """The API returns bare arrays today; tolerate a wrapping object."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("conversations", "data", "items", "results", "organizations"):
            val = payload.get(key)
            if isinstance(val, list):
                return val
    return []


def list_organizations(session_key: str) -> list[dict]:
    return [o for o in _unwrap_list(_fetch_json(f"{BASE_URL}/api/organizations", session_key))
            if isinstance(o, dict)]


def pick_organization(session_key: str) -> str:
    """``MEMEE_CLAUDE_ORG`` if set, else the first org uuid the account lists."""
    pinned = (os.environ.get(ORG_ENV) or "").strip()
    if pinned:
        return pinned
    orgs = list_organizations(session_key)
    for org in orgs:
        uuid = str(org.get("uuid") or org.get("id") or "").strip()
        if uuid:
            return uuid
    raise ClaudeAiError("claude.ai listed no organization for this session key.")


def list_conversations(session_key: str, org: str) -> list[dict]:
    url = f"{BASE_URL}/api/organizations/{urlparse.quote(org)}/chat_conversations"
    return [c for c in _unwrap_list(_fetch_json(url, session_key)) if isinstance(c, dict)]


def get_conversation(session_key: str, org: str, uuid: str) -> dict:
    url = (
        f"{BASE_URL}/api/organizations/{urlparse.quote(org)}/chat_conversations/"
        f"{urlparse.quote(uuid)}?tree=True&rendering_mode=messages&render_all_tools=true"
    )
    payload = _fetch_json(url, session_key)
    return payload if isinstance(payload, dict) else {}


# ── normalisation to the Claude-export shape ───────────────────────────────


def _message_text(msg: dict) -> str:
    text = msg.get("text")
    if isinstance(text, str) and text.strip():
        return text
    content = msg.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type", "text") == "text":
                t = block.get("text")
                if isinstance(t, str) and t.strip():
                    parts.append(t)
        if parts:
            return "\n".join(parts)
    return ""


def to_export_record(detail: dict, listing: dict | None = None) -> dict | None:
    """One conversation in the shape ``import_adapters.claude`` parses.

    Only ``sender``/text/timestamps survive — attachments, tool blocks and
    the server-side ``summary`` are dropped. The summary is dropped on
    purpose: the export adapter prefers it over the thread when present,
    but a live thread's *corrections* (what the miner is after) live in the
    user turns, not in a one-paragraph recap. Returns ``None`` when there is
    no prose at all.
    """
    listing = listing or {}
    uuid = str(detail.get("uuid") or listing.get("uuid") or "").strip()
    if not uuid:
        return None
    messages = detail.get("chat_messages")
    if not isinstance(messages, list):
        messages = []
    out_msgs: list[dict] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        sender = str(msg.get("sender") or msg.get("role") or "").strip().lower()
        if sender not in ("human", "assistant"):
            continue
        text = _message_text(msg).strip()
        if not text:
            continue
        out_msgs.append({
            "sender": sender,
            "text": text,
            "created_at": msg.get("created_at") or msg.get("updated_at"),
        })
    if not out_msgs:
        return None
    return {
        "uuid": uuid,
        "name": str(detail.get("name") or listing.get("name") or "").strip(),
        "created_at": detail.get("created_at") or listing.get("created_at"),
        "updated_at": detail.get("updated_at") or listing.get("updated_at"),
        "chat_messages": out_msgs,
    }


def load(path: str | None) -> list[Conversation]:
    """Adapter contract for ``get_adapter("claude-ai")``.

    The puller writes the conversations it fetched as a ``conversations.json``
    in the Claude data-export shape, so parsing is the export adapter's job.
    """
    from memee.engine.import_adapters.claude import load as _load_export

    return _load_export(path)


# ── pull planning ──────────────────────────────────────────────────────────


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass
class PullPlan:
    org: str
    candidates: list[dict] = field(default_factory=list)   # listing rows to fetch
    unchanged: int = 0
    recent: int = 0
    truncated: int = 0      # left for the next run because of ``max``


def plan_pull(listing: list[dict], org_cursor: dict[str, str], *,
              max_n: int, now: datetime | None = None, org: str = "") -> PullPlan:
    """Decide which listed conversations to fetch this run — pure, no I/O."""
    now = now or _now()
    plan = PullPlan(org=org)
    wanted: list[tuple[datetime, dict]] = []
    for row in listing:
        uuid = str(row.get("uuid") or "").strip()
        if not uuid:
            continue
        updated_raw = row.get("updated_at") or row.get("created_at")
        updated = _parse_ts(updated_raw)
        if updated is not None and now - updated < RECENT_WINDOW:
            plan.recent += 1
            continue
        if org_cursor.get(uuid) == str(updated_raw or ""):
            plan.unchanged += 1
            continue
        wanted.append((updated or datetime.min.replace(tzinfo=timezone.utc), row))
    # Newest first: a first run against a long backlog should capture what
    # matters now; the per-uuid cursor makes the order irrelevant for
    # correctness, the remainder is picked up on the following runs.
    wanted.sort(key=lambda pair: pair[0], reverse=True)
    if max_n >= 0 and len(wanted) > max_n:
        plan.truncated = len(wanted) - max_n
        wanted = wanted[:max_n]
    plan.candidates = [row for _ts, row in wanted]
    return plan


def default_max() -> int:
    raw = (os.environ.get(MAX_ENV) or "").strip()
    if raw.isdigit():
        return int(raw)
    return DEFAULT_MAX


# ── the pull itself ────────────────────────────────────────────────────────


@dataclass
class PullResult:
    configured: bool = True
    dry_run: bool = False
    org: str = ""
    listed: int = 0
    fetched: int = 0
    unchanged: int = 0
    recent: int = 0
    truncated: int = 0
    empty: int = 0                    # fetched but no prose (deleted / blank)
    conversations: list[dict] = field(default_factory=list)  # {uuid, title, turns}
    summary: Any = None               # ImportSummary from run_import
    staged: int = 0                   # memories now sitting in the pen
    tagged: int = 0
    message: str = ""

    def as_dict(self) -> dict:
        out = {k: v for k, v in self.__dict__.items() if k not in ("summary", "conversations")}
        out["conversations"] = len(self.conversations)
        if self.summary is not None and hasattr(self.summary, "as_dict"):
            out["import"] = self.summary.as_dict()
        return out


def _stage_source_tag(session_factory: Callable[[], Any] | None = None) -> int:
    """Add :data:`SOURCE_TAG` to every memory the puller minted that lacks it.

    The granular import path stamps provenance (``source_agent``) but only
    the consolidated paths add a source tag; the Inbox wants both, so the
    puller adds its own tag after the fact. Returns how many rows changed.
    """
    from memee.engine.tag_index import sync_memory_tags
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Memory

    session = session_factory() if session_factory else get_session(init_db())
    changed = 0
    try:
        rows = (
            session.query(Memory)
            .filter(Memory.source_agent.like(f"{SOURCE_AGENT}%"))
            .all()
        )
        for mem in rows:
            tags = list(mem.tags or [])
            if SOURCE_TAG in tags:
                continue
            mem.tags = tags + [SOURCE_TAG]
            sync_memory_tags(session, mem)
            changed += 1
        if changed:
            session.commit()
        else:
            session.rollback()
    finally:
        session.close()
    return changed


def _count_staged() -> int:
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Memory
    from memee.storage.staging import staged_memories

    session = get_session(init_db())
    try:
        return staged_memories(
            session.query(Memory).filter(Memory.source_agent.like(f"{SOURCE_AGENT}%"))
        ).count()
    finally:
        session.close()


def _import_records(records: list[dict], *, source: str, commit: bool) -> Any:
    """Write ``records`` as a Claude-export ``conversations.json`` in a scratch
    dir and run the shared import pipeline over it (staged, no reduction pass
    — the nightly dream owns consolidation, an hourly sync must stay light)."""
    from memee.engine.import_history import run_import

    with tempfile.TemporaryDirectory(prefix="memee-sync-") as tmp:
        snapshot = Path(tmp) / "conversations.json"
        snapshot.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
        return run_import(
            source, str(snapshot),
            commit=commit, active=False,
            consolidate=False,
        )


def pull(*, dry_run: bool = False, max_n: int | None = None,
         sleep: Callable[[float], None] | None = None) -> PullResult:
    """Run one incremental pull. Never writes on ``dry_run``; on any
    :class:`ClaudeAiError` the conversation cursor is left untouched (only the
    ``runs`` bookkeeping records the failure) and the error propagates for
    the CLI to print."""
    result = PullResult(dry_run=dry_run)
    key = resolve_session_key()
    if not key:
        result.configured = False
        result.message = (
            "claude.ai sync is not configured — no session key. Put the claude.ai "
            f"`sessionKey` cookie in {SESSION_KEY_ENV}, or store it once with:\n"
            f"  security add-generic-password -s {KEYCHAIN_SERVICE} -a "
            f"{KEYCHAIN_ACCOUNT} -w '<sessionKey>' -U"
        )
        return result

    sleep = sleep or time.sleep
    limit = default_max() if max_n is None else int(max_n)
    cursor = load_cursor()

    try:
        org = pick_organization(key)
        result.org = org
        listing = list_conversations(key, org)
        result.listed = len(listing)
        org_cursor = cursor["orgs"].setdefault(org, {})
        if not isinstance(org_cursor, dict):
            org_cursor = cursor["orgs"][org] = {}
        plan = plan_pull(listing, org_cursor, max_n=limit, org=org)
        result.unchanged, result.recent, result.truncated = (
            plan.unchanged, plan.recent, plan.truncated
        )

        records: list[dict] = []
        seen_cursor: dict[str, str] = {}
        for i, row in enumerate(plan.candidates):
            uuid = str(row.get("uuid"))
            detail = get_conversation(key, org, uuid)
            result.fetched += 1
            rec = to_export_record(detail, row)
            stamp = str(row.get("updated_at") or row.get("created_at") or "")
            seen_cursor[uuid] = stamp
            if rec is None:
                result.empty += 1
            else:
                records.append(rec)
                result.conversations.append({
                    "uuid": uuid, "title": rec["name"] or "(untitled)",
                    "turns": len(rec["chat_messages"]), "updated_at": stamp,
                })
            if i + 1 < len(plan.candidates) and SLEEP_BETWEEN_S > 0:
                sleep(SLEEP_BETWEEN_S)
    except ClaudeAiError as exc:
        if not dry_run:
            _note_run(cursor, ok=False, error=str(exc))
            save_cursor(cursor)
        raise

    if records:
        result.summary = _import_records(records, source=SOURCE, commit=not dry_run)

    if dry_run:
        result.message = "dry-run: nothing written, cursor untouched."
        return result

    if records:
        result.tagged = _stage_source_tag()
    org_cursor.update(seen_cursor)
    result.staged = _count_staged()
    _note_run(cursor, ok=True, summary={
        "listed": result.listed, "fetched": result.fetched,
        "unchanged": result.unchanged, "recent": result.recent,
        "staged_total": result.staged,
    })
    save_cursor(cursor)
    return result


# ── official fallback: the claude.ai data-export zip ───────────────────────


@dataclass
class ExportResult:
    dry_run: bool = False
    zip_path: str = ""
    sha256: str = ""
    found: bool = False
    already_imported: bool = False
    summary: Any = None
    message: str = ""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _zip_conversations_member(zf: zipfile.ZipFile) -> str | None:
    """The ``conversations.json`` member (top-level or one folder deep)."""
    best: str | None = None
    for name in zf.namelist():
        if name.endswith("/") or ".." in name or name.startswith("/"):
            continue
        if Path(name).name == "conversations.json":
            if best is None or name.count("/") < best.count("/"):
                best = name
    return best


def find_export_zip(watch_dir: Path) -> Path | None:
    """Newest ``data-*.zip`` in ``watch_dir`` that carries a ``conversations.json``."""
    watch_dir = Path(watch_dir).expanduser()
    if not watch_dir.is_dir():
        return None
    zips = sorted(
        (p for p in watch_dir.glob("data-*.zip") if p.is_file()),
        key=lambda p: p.stat().st_mtime, reverse=True,
    )
    for candidate in zips:
        try:
            with zipfile.ZipFile(candidate) as zf:
                if _zip_conversations_member(zf):
                    return candidate
        except (zipfile.BadZipFile, OSError):
            continue
    return None


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    dest = dest.resolve()
    for info in zf.infolist():
        target = (dest / info.filename).resolve()
        if dest not in target.parents and target != dest:
            continue  # path traversal — skip the member
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, target.open("wb") as out:
            out.write(src.read())


def import_export_zip(zip_path: Path, *, dry_run: bool = False) -> ExportResult:
    """Import one claude.ai data-export zip through the ``claude`` adapter into
    staging. The zip's sha256 is remembered in the cursor file so a second run
    over the same file is a no-op. Provenance is ``import:claude`` — identical
    to a manual ``memee import claude``."""
    from memee.engine.import_history import run_import

    zip_path = Path(zip_path)
    result = ExportResult(dry_run=dry_run, zip_path=str(zip_path), found=True)
    result.sha256 = _sha256_file(zip_path)
    cursor = load_cursor()
    exports = cursor.setdefault("exports", {})
    if result.sha256 in exports:
        result.already_imported = True
        prev = exports[result.sha256]
        when = prev.get("at", "?") if isinstance(prev, dict) else "?"
        result.message = f"already imported on {when} — nothing to do."
        return result

    with tempfile.TemporaryDirectory(prefix="memee-export-") as tmp:
        root = Path(tmp)
        try:
            with zipfile.ZipFile(zip_path) as zf:
                member = _zip_conversations_member(zf)
                if member is None:
                    raise ClaudeAiError(f"{zip_path.name} holds no conversations.json")
                _safe_extract(zf, root)
        except zipfile.BadZipFile:
            raise ClaudeAiError(f"{zip_path.name} is not a zip file") from None
        export_dir = (root / member).parent
        result.summary = run_import(
            "claude", str(export_dir),
            commit=not dry_run, active=False, consolidate=False,
        )

    if dry_run:
        result.message = "dry-run: nothing written, cursor untouched."
        return result

    exports[result.sha256] = {
        "file": zip_path.name,
        "at": _now().isoformat(timespec="seconds"),
    }
    _note_run(cursor, ok=True, kind="claude-export", summary={
        "file": zip_path.name,
        "conversations": getattr(result.summary, "conversations", 0),
    })
    save_cursor(cursor)
    result.message = "imported into staging."
    return result


# ── status ─────────────────────────────────────────────────────────────────


def status() -> dict[str, Any]:
    """What ``memee sync status`` prints. Never raises, never hits the network."""
    cursor = load_cursor()
    orgs = cursor.get("orgs") or {}
    tracked = sum(len(v) for v in orgs.values() if isinstance(v, dict))
    runs = cursor.get("runs") or {}
    key_source = ""
    if (os.environ.get(SESSION_KEY_ENV) or "").strip():
        key_source = "env"
    elif _keychain_session_key():
        key_source = "keychain"
    return {
        "configured": bool(key_source),
        "key_source": key_source,
        "cursor_path": str(cursor_path()),
        "orgs": len(orgs),
        "tracked_conversations": tracked,
        "exports_imported": len(cursor.get("exports") or {}),
        "last_run": runs.get("last_run", ""),
        "last_ok": runs.get("last_ok", ""),
        "last_kind": runs.get("last_kind", ""),
        "last_error": runs.get("last_error", ""),
        "last_summary": runs.get("last_summary") or {},
    }
