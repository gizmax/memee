"""OAuth 2.1 authorization server for Memee's streamable-HTTP transport.

Wave 3.1 of ``docs/one-memory-plan.md``. The Claude apps (web + iOS +
Android) and ChatGPT's developer-mode connectors both speak the MCP
authorization spec: discover metadata, register themselves dynamically,
run an authorization-code flow with PKCE, then send a bearer token. This
module makes Memee that authorization server *and* that resource server
— a single-user one, because a Memee brain is one person's Mac behind a
Tailscale Funnel, not a multi-tenant IdP.

**What the MCP SDK does, and what is ours.** ``mcp.server.auth`` ships
the whole protocol surface: the RFC 8414 / RFC 9728 metadata documents,
``/authorize`` (request validation, redirect-URI matching, PKCE challenge
capture, RFC 6749 §4.1.2.1 error redirects), ``/token`` (client
authentication, PKCE verification, redirect-URI binding, both grants),
``/register`` (RFC 7591), and ``/revoke`` (RFC 7009). All of that is used
as-is via :func:`mcp.server.auth.routes.create_auth_routes`. What the SDK
deliberately leaves to the implementer is the two things it cannot know:

* **the store** — :class:`OAuthStore`, a small SQLite file of its own at
  ``~/.memee/oauth-state.sqlite``. Deliberately *not* a table in
  ``memee.db``: the engine's schema is under Alembic parity tests and
  OAuth state is throwaway session data, not memory.
* **the user interaction** — :class:`MemeeOAuthProvider.authorize`
  returns a redirect to our own consent page, which asks for the *owner
  code*: a secret generated on first start into
  ``~/.memee/oauth-owner-code`` (0600). Without it, anyone who learned
  the Funnel URL could complete the flow and authorize themselves. The
  owner code is what makes "single-user" mean something.

Tokens are opaque random strings; only their SHA-256 hashes are stored,
so a leaked state file cannot be replayed. Authorization codes are
single-use — claimed by one conditional UPDATE, so two racing ``/token``
requests cannot both win — and bound to client, redirect URI and PKCE
challenge; a replayed code revokes the whole grant it produced, and so
does a replayed refresh token.

``/register`` cannot be authenticated (it is how a client introduces
itself), so it is *bounded* instead: capped field lengths, a ceiling on
how many registrations the store holds, eviction of ones that never
produced a token, and a sweep on the same traffic that creates them.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from html import escape
from pathlib import Path
from urllib.parse import urlparse

from pydantic import AnyHttpUrl, AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

# ── Names and knobs ──

PUBLIC_URL_ENV = "MEMEE_PUBLIC_URL"
OWNER_CODE_ENV = "MEMEE_OWNER_CODE"

STATE_DB_FILENAME = "oauth-state.sqlite"
OWNER_CODE_FILENAME = "oauth-owner-code"

CONSENT_PATH = "/consent"

#: Scope handed to clients that register without asking for one.
DEFAULT_SCOPE = "memee"

ACCESS_TOKEN_TTL = 3600           # 1 hour, per the plan
REFRESH_TOKEN_TTL = 30 * 86400    # 30 days; rotated on every use
AUTH_CODE_TTL = 300               # 5 minutes, single use
PENDING_TTL = 600                 # consent page lifetime

#: A registration that never produced a token and is older than this is
#: garbage: the whole authorization-code flow takes minutes, not a day.
#: Sweeping them is what keeps ``/register`` — which must stay unauthenticated,
#: it is how a connector introduces itself — from being an append-only disk.
UNUSED_CLIENT_TTL = 86400         # 24 hours

#: How many registrations the store will hold at once. A single-user brain
#: pairs with a handful of connectors; a hundred is already generous, and
#: past it the oldest tokenless registrations are evicted before a new one
#: is refused outright.
MAX_CLIENTS = int(os.environ.get("MEMEE_MAX_OAUTH_CLIENTS", "100") or 100)

#: Per-field caps on what an unauthenticated caller may store (RFC 7591 sets
#: no limits at all). Generous next to what real clients send — Claude's
#: ``client_name`` is "Claude", its redirect URI ~50 chars — and small enough
#: that filling the disk would take longer than anyone will keep trying.
MAX_CLIENT_NAME_LEN = 256
MAX_CLIENT_URI_LEN = 512
MAX_REDIRECT_URI_LEN = 2048
MAX_REDIRECT_URIS = 10

#: 8 characters is a weekend of offline guessing once the file leaks; the
#: generated code has always been 32. This only binds ``MEMEE_OWNER_CODE``.
_MIN_OWNER_CODE_LEN = 16

#: Owner-code attempts before a parked authorization request is destroyed.
#: The owner retypes a typo; a script gets five tries per ``/authorize``,
#: and has to walk the whole flow again for five more.
MAX_OWNER_CODE_ATTEMPTS = 5

#: Failed attempts from one address before the consent page stops answering
#: at all, and the window that counts them.
MAX_OWNER_CODE_FAILURES_PER_IP = 20
OWNER_CODE_FAILURE_WINDOW = 900   # 15 minutes

#: Fixed delay on a wrong owner code. ``asyncio.sleep``, so it costs the
#: attacker a round trip without blocking the event loop for anyone else.
OWNER_CODE_FAIL_DELAY = 0.75

#: Minimum gap between opportunistic ``cleanup_expired`` sweeps.
CLEANUP_INTERVAL = 60

#: ``tokens.kind`` of a refresh token that has already been rotated. Kept
#: (not deleted) until its original expiry so replay is detectable.
REFRESH_USED = "refresh-used"

logger = logging.getLogger("memee.oauth")


class OAuthConfigError(ValueError):
    """Raised for an unusable OAuth configuration (bad public URL, weak code)."""


def _now() -> float:
    """Single time source, so tests can move the clock with monkeypatch."""
    return time.time()


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def memee_home() -> Path:
    """``~/.memee``, honouring ``MEMEE_HOME`` like the rest of the codebase."""
    return Path(os.environ.get("MEMEE_HOME") or (Path.home() / ".memee"))


def state_db_path() -> Path:
    return memee_home() / STATE_DB_FILENAME


def owner_code_path() -> Path:
    return memee_home() / OWNER_CODE_FILENAME


def stat_mode(path: Path) -> int:
    """Permission bits of ``path`` (owner-only files must read 0o600)."""
    return path.stat().st_mode & 0o777


# ── Public URL / issuer ──


def resolve_public_url(explicit: str | None = None) -> str:
    """Externally reachable base URL, or ``""`` when OAuth is switched off.

    This is the OAuth issuer *and* the base of the resource identifier, so
    it has to be the URL clients actually type into their connector
    settings — the Funnel hostname, not the bind address. No trailing
    slash, no path, no query: RFC 8414 forbids the latter two on an
    issuer, and every metadata document is derived from this string.
    """
    # An empty flag means "not given", so the environment still wins —
    # the same precedence the token and path-secret resolvers use.
    raw = (explicit or "").strip() or (os.environ.get(PUBLIC_URL_ENV) or "").strip()
    raw = raw.rstrip("/")
    if not raw:
        return ""

    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise OAuthConfigError(
            f"invalid {PUBLIC_URL_ENV}: {raw!r} — must be an absolute http(s) URL, "
            "e.g. https://myhost.example.ts.net"
        )
    if not parsed.netloc:
        raise OAuthConfigError(f"invalid {PUBLIC_URL_ENV}: {raw!r} — missing host")
    if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise OAuthConfigError(
            f"invalid {PUBLIC_URL_ENV}: {raw!r} — the issuer must be a bare "
            "scheme://host[:port] with no path, query or fragment"
        )
    if parsed.scheme != "https" and not _is_loopback_host(parsed.hostname):
        raise OAuthConfigError(
            f"invalid {PUBLIC_URL_ENV}: {raw!r} — OAuth requires https "
            "(plain http is allowed only for localhost during development)"
        )
    return f"{parsed.scheme}://{parsed.netloc}"


def _is_loopback_host(host: str | None) -> bool:
    return (host or "").strip("[]").lower() in {"localhost", "127.0.0.1", "::1"}


def public_url_host(public_url: str) -> str:
    """``netloc`` of a resolved public URL (for the Host allowlist)."""
    return urlparse(public_url).netloc if public_url else ""


# ── Owner code ──


def ensure_owner_code(path: Path | None = None) -> str:
    """Return the owner code, creating it on first use.

    ``MEMEE_OWNER_CODE`` wins when set (launchd plists, headless boxes);
    otherwise the code lives in ``~/.memee/oauth-owner-code`` with mode
    0600 and is generated once. It is never logged and never echoed back
    to the browser.
    """
    override = (os.environ.get(OWNER_CODE_ENV) or "").strip()
    if override:
        if len(override) < _MIN_OWNER_CODE_LEN:
            raise OAuthConfigError(
                f"{OWNER_CODE_ENV} is too short: at least "
                f"{_MIN_OWNER_CODE_LEN} characters, please."
            )
        return override

    target = path or owner_code_path()
    if target.exists():
        existing = target.read_text(encoding="utf-8").strip()
        if existing:
            return existing

    code = secrets.token_urlsafe(24)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Create 0600 from the start — never a window where the code is
    # world-readable, which a write-then-chmod would leave open.
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(code + "\n")
    try:
        os.chmod(target, 0o600)
    except OSError:  # pragma: no cover — exotic filesystems
        pass
    return code


def verify_owner_code(presented: str, expected: str) -> bool:
    """Constant-time comparison of the presented owner code."""
    if not expected:  # pragma: no cover — ensure_owner_code never returns ""
        return False
    return hmac.compare_digest((presented or "").strip().encode(), expected.encode())


# ── Store ──


_SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    client_id     TEXT PRIMARY KEY,
    client_json   TEXT NOT NULL,
    created_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS pending (
    request_id    TEXT PRIMARY KEY,
    client_id     TEXT NOT NULL,
    params_json   TEXT NOT NULL,
    expires_at    REAL NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS codes (
    code_hash     TEXT PRIMARY KEY,
    client_id     TEXT NOT NULL,
    params_json   TEXT NOT NULL,
    expires_at    REAL NOT NULL,
    used_at       REAL,
    grant_id      TEXT
);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash    TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,          -- 'access' | 'refresh'
    grant_id      TEXT NOT NULL,
    client_id     TEXT NOT NULL,
    scopes        TEXT NOT NULL,          -- space separated
    resource      TEXT,
    expires_at    REAL,
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tokens_grant ON tokens(grant_id);
CREATE INDEX IF NOT EXISTS idx_clients_created ON clients(created_at);
"""

#: A registration with nothing live attached to it. Shared by the expiry
#: sweep and the eviction path so "idle" means one thing in both.
_IDLE_CLIENT_SQL = (
    "client_id NOT IN (SELECT client_id FROM tokens) "
    "AND client_id NOT IN (SELECT client_id FROM codes) "
    "AND client_id NOT IN (SELECT client_id FROM pending)"
)


class OAuthStore:
    """SQLite-backed persistence for clients, codes and token hashes.

    Its own file, its own schema, no SQLAlchemy metadata — the engine's
    Alembic parity test enumerates ``memee.db`` and must not grow OAuth
    session tables it would then have to migrate forever.
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else state_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existed = self.path.exists()
        # check_same_thread=False: uvicorn/TestClient run the ASGI app on a
        # different thread than the one that built it. A single lock keeps
        # the connection serialised.
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._last_cleanup = 0.0
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()
        if not existed:
            try:
                os.chmod(self.path, 0o600)
            except OSError:  # pragma: no cover
                pass
        self.cleanup_expired()

    # -- lifecycle --

    def _migrate(self) -> None:
        """Add columns a state file written by an older Memee is missing.

        ``CREATE TABLE IF NOT EXISTS`` is a no-op on an existing table, so a
        new column has to be added by hand. There is exactly one so far —
        ``pending.attempts``, which counts owner-code tries — and the store
        is throwaway session data, so this stays a list of ALTERs rather than
        growing a migration framework. Caller holds the lock.
        """
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(pending)").fetchall()
        }
        if "attempts" not in columns:
            self._conn.execute(
                "ALTER TABLE pending ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def cleanup_expired(self) -> int:
        """Drop expired pending requests, codes, tokens and dead clients.

        Order matters: pending requests and codes go first, so the client
        sweep that follows sees only registrations with nothing live left
        attached to them. A client is dead when it is older than
        ``UNUSED_CLIENT_TTL`` and holds no token, no unexpired code and no
        parked consent request — i.e. it registered and never came back.
        """
        now = _now()
        with self._lock:
            cur = self._conn.execute("DELETE FROM pending WHERE expires_at < ?", (now,))
            removed = cur.rowcount or 0
            cur = self._conn.execute("DELETE FROM codes WHERE expires_at < ?", (now,))
            removed += cur.rowcount or 0
            cur = self._conn.execute(
                "DELETE FROM tokens WHERE expires_at IS NOT NULL AND expires_at < ?",
                (now,),
            )
            removed += cur.rowcount or 0
            cur = self._conn.execute(
                f"DELETE FROM clients WHERE created_at < ? AND {_IDLE_CLIENT_SQL}",
                (now - UNUSED_CLIENT_TTL,),
            )
            removed += cur.rowcount or 0
            self._conn.commit()
        self._last_cleanup = now
        return removed

    def maybe_cleanup(self, interval: float = CLEANUP_INTERVAL) -> int:
        """Sweep, but at most once per ``interval``.

        Called from ``/register`` and ``/authorize`` — the two endpoints an
        unauthenticated caller can reach — so the store is tidied by the
        same traffic that grows it, not only by a process restart the box
        may not see for months.
        """
        if _now() - self._last_cleanup < interval:
            return 0
        return self.cleanup_expired()

    # -- clients --

    def put_client(self, client: OAuthClientInformationFull) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO clients (client_id, client_json, created_at) "
                "VALUES (?, ?, ?)",
                (
                    str(client.client_id),
                    json.dumps(client.model_dump(mode="json", exclude_none=True)),
                    _now(),
                ),
            )
            self._conn.commit()

    def evict_idle_clients(self, keep: int) -> int:
        """Drop the oldest registrations that hold nothing live, down to ``keep``.

        The escape valve behind ``MAX_CLIENTS``: a legitimate new connector
        should not be refused because a burst of junk registrations got there
        first. Anything with a token, a live code or a parked request is
        never touched, so a working connector cannot be evicted by flooding.
        """
        with self._lock:
            total = int(
                self._conn.execute("SELECT COUNT(*) AS n FROM clients").fetchone()["n"]
            )
            surplus = total - keep
            if surplus <= 0:
                return 0
            cur = self._conn.execute(
                f"DELETE FROM clients WHERE client_id IN ("
                f"  SELECT client_id FROM clients WHERE {_IDLE_CLIENT_SQL}"
                f"  ORDER BY created_at ASC LIMIT ?"
                f")",
                (surplus,),
            )
            self._conn.commit()
        return cur.rowcount or 0

    def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT client_json FROM clients WHERE client_id = ?", (client_id,)
            ).fetchone()
        if row is None:
            return None
        return OAuthClientInformationFull.model_validate(json.loads(row["client_json"]))

    def count_clients(self) -> int:
        with self._lock:
            return int(
                self._conn.execute("SELECT COUNT(*) AS n FROM clients").fetchone()["n"]
            )

    # -- pending consent requests --

    def put_pending(self, request_id: str, client_id: str, params: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO pending "
                "(request_id, client_id, params_json, expires_at) VALUES (?, ?, ?, ?)",
                (request_id, client_id, json.dumps(params), _now() + PENDING_TTL),
            )
            self._conn.commit()

    def take_pending(self, request_id: str, *, consume: bool) -> dict | None:
        """Load a pending request; ``consume`` deletes it in the same breath."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pending WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                return None
            if row["expires_at"] < _now():
                self._conn.execute(
                    "DELETE FROM pending WHERE request_id = ?", (request_id,)
                )
                self._conn.commit()
                return None
            if consume:
                self._conn.execute(
                    "DELETE FROM pending WHERE request_id = ?", (request_id,)
                )
                self._conn.commit()
        payload = json.loads(row["params_json"])
        payload["client_id"] = row["client_id"]
        return payload

    def fail_pending(self, request_id: str, limit: int) -> int:
        """Count one failed owner-code attempt; destroy the request at ``limit``.

        Returns the attempt number just recorded. The parked request is what
        an online guesser needs, so taking it away after a handful of misses
        is the actual rate limit: the attacker has to walk ``/authorize``
        again — and the owner, who mistyped once, simply retypes.
        """
        with self._lock:
            self._conn.execute(
                "UPDATE pending SET attempts = attempts + 1 WHERE request_id = ?",
                (request_id,),
            )
            row = self._conn.execute(
                "SELECT attempts FROM pending WHERE request_id = ?", (request_id,)
            ).fetchone()
            attempts = int(row["attempts"]) if row else 0
            if attempts >= limit:
                self._conn.execute(
                    "DELETE FROM pending WHERE request_id = ?", (request_id,)
                )
            self._conn.commit()
        return attempts

    # -- authorization codes --

    def put_code(self, code: str, client_id: str, params: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO codes (code_hash, client_id, params_json, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (_sha256(code), client_id, json.dumps(params), _now() + AUTH_CODE_TTL),
            )
            self._conn.commit()

    def get_code(self, code: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM codes WHERE code_hash = ?", (_sha256(code),)
            ).fetchone()

    def claim_code(self, code: str, grant_id: str) -> bool:
        """Mark a code used, but only if nobody else did. True when we won.

        One conditional UPDATE, not a read followed by a write: two ``/token``
        requests carrying the same code used to both see ``used_at IS NULL``
        between their separate lock acquisitions and both walk away with a
        grant. ``WHERE used_at IS NULL`` makes the check and the mark the
        same statement, so exactly one of them can ever get a rowcount of 1.
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE codes SET used_at = ?, grant_id = ? "
                "WHERE code_hash = ? AND used_at IS NULL",
                (_now(), grant_id, _sha256(code)),
            )
            self._conn.commit()
        return (cur.rowcount or 0) == 1

    # -- tokens --

    def put_token(
        self,
        token: str,
        *,
        kind: str,
        grant_id: str,
        client_id: str,
        scopes: list[str],
        resource: str | None,
        expires_at: float | None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO tokens (token_hash, kind, grant_id, client_id, "
                "scopes, resource, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _sha256(token),
                    kind,
                    grant_id,
                    client_id,
                    " ".join(scopes),
                    resource,
                    expires_at,
                    _now(),
                ),
            )
            self._conn.commit()

    def claim_refresh_token(self, token: str) -> sqlite3.Row | None:
        """Consume a refresh token, returning its row. None if already used.

        Rotation used to be a ``DELETE``, which threw away the one thing a
        replay needs: the grant the token belonged to. The row is kept under
        :data:`REFRESH_USED` until its original expiry instead, so a second
        presentation is *detectable* (OAuth 2.1 §4.3.1) rather than merely
        unknown — and cannot mint a brand-new grant out of nothing.
        """
        digest = _sha256(token)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tokens WHERE token_hash = ? AND kind = 'refresh'",
                (digest,),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE tokens SET kind = ? WHERE token_hash = ?",
                (REFRESH_USED, digest),
            )
            self._conn.commit()
        return row

    def get_token(self, token: str, kind: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM tokens WHERE token_hash = ? AND kind = ?",
                (_sha256(token), kind),
            ).fetchone()

    def delete_token(self, token: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM tokens WHERE token_hash = ?", (_sha256(token),)
            )
            self._conn.commit()

    def revoke_grant(self, grant_id: str) -> int:
        """Drop every token minted under one grant (access *and* refresh)."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tokens WHERE grant_id = ?", (grant_id,)
            )
            self._conn.commit()
        return cur.rowcount or 0

    def count_tokens(self, kind: str | None = None) -> int:
        with self._lock:
            if kind is None:
                row = self._conn.execute("SELECT COUNT(*) AS n FROM tokens").fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM tokens WHERE kind = ?", (kind,)
                ).fetchone()
        return int(row["n"])


# ── Provider ──


def _validate_redirect_uri(uri: AnyUrl) -> None:
    """Only https, or http on loopback for local development.

    RFC 7591 lets a server reject metadata it does not like; an
    unencrypted redirect target on the public internet would hand the
    authorization code to anyone on the path.
    """
    raw = str(uri)
    parsed = urlparse(raw)
    if parsed.fragment:
        raise RegistrationError(
            error="invalid_redirect_uri",
            error_description=f"redirect_uri must not contain a fragment: {raw}",
        )
    if parsed.scheme == "https" and parsed.netloc:
        return
    if parsed.scheme == "http" and _is_loopback_host(parsed.hostname):
        return
    raise RegistrationError(
        error="invalid_redirect_uri",
        error_description=(
            f"redirect_uri must be https (or http on localhost for development): {raw}"
        ),
    )


def _too_long(label: str, value: str | None, limit: int) -> None:
    """Reject an oversized registration field.

    ``/register`` has to stay unauthenticated — it is how a connector
    introduces itself before anyone can prove anything — so the only defence
    against a caller that posts a 200 KB ``client_name`` three hundred times
    is to refuse the field. RFC 7591 sets no length limits; this is our
    policy, and ``invalid_client_metadata`` is exactly what it is for.
    """
    if value is not None and len(str(value)) > limit:
        raise RegistrationError(
            error="invalid_client_metadata",
            error_description=(
                f"{label} is too long: {len(str(value))} characters, "
                f"the maximum is {limit}."
            ),
        )


class MemeeOAuthProvider:
    """Single-user :class:`OAuthAuthorizationServerProvider` over :class:`OAuthStore`.

    Every method here is called by the SDK's own handlers; the SDK owns
    request parsing, PKCE verification and error shapes. This class owns
    persistence, token minting and the one policy decision the protocol
    cannot make for us: *is the person at the consent screen the owner?*
    """

    def __init__(
        self,
        *,
        issuer_url: str,
        store: OAuthStore | None = None,
        owner_code: str | None = None,
    ):
        self.issuer_url = issuer_url.rstrip("/")
        self.store = store if store is not None else OAuthStore()
        self.owner_code = owner_code if owner_code is not None else ensure_owner_code()
        #: Set by :func:`build_oauth_routes`; the audience ``verify_bearer``
        #: enforces. Empty means "not wired up", and audience is not checked.
        self.resource_url = ""
        #: Failed consent timestamps per client address, best effort: an
        #: in-memory counter is enough to make online guessing expensive,
        #: and losing it on restart is not a security boundary — the
        #: per-request attempt counter in the store is.
        self._ip_failures: dict[str, list[float]] = {}

    # -- clients (RFC 7591) --

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.store.get_client(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.store.maybe_cleanup()
        _too_long("client_name", client_info.client_name, MAX_CLIENT_NAME_LEN)
        _too_long(
            "client_uri",
            str(client_info.client_uri) if client_info.client_uri else None,
            MAX_CLIENT_URI_LEN,
        )
        for field in ("logo_uri", "tos_uri", "policy_uri", "software_id",
                      "software_version", "jwks_uri"):
            value = getattr(client_info, field, None)
            _too_long(field, str(value) if value else None, MAX_CLIENT_URI_LEN)
        uris = client_info.redirect_uris or []
        if len(uris) > MAX_REDIRECT_URIS:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description=(
                    f"too many redirect_uris: {len(uris)}, "
                    f"the maximum is {MAX_REDIRECT_URIS}."
                ),
            )
        for uri in uris:
            _too_long("redirect_uri", str(uri), MAX_REDIRECT_URI_LEN)
            _validate_redirect_uri(uri)
        if not client_info.scope:
            client_info.scope = DEFAULT_SCOPE

        if self.store.count_clients() >= MAX_CLIENTS:
            # Evict registrations that never became anything before refusing
            # a caller who might be the real connector.
            self.store.evict_idle_clients(MAX_CLIENTS - 1)
            if self.store.count_clients() >= MAX_CLIENTS:
                logger.warning(
                    "client registration refused: %d clients stored (max %d)",
                    self.store.count_clients(), MAX_CLIENTS,
                )
                raise RegistrationError(
                    error="invalid_client_metadata",
                    error_description=(
                        "this Memee is already holding the maximum number of "
                        "registered clients; revoke one before registering another."
                    ),
                )
        self.store.put_client(client_info)

    # -- authorization --

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        """Park the request and send the browser to our consent page.

        The SDK has already validated ``response_type``, the redirect URI
        against the registration, the scope, and that a PKCE challenge is
        present. What is left is the human step.
        """
        self.store.maybe_cleanup()
        request_id = secrets.token_urlsafe(18)
        self.store.put_pending(
            request_id,
            str(client.client_id),
            {
                # Anti-CSRF: the consent form carries this back, so a POST
                # forged from another origin (which can guess a request_id
                # no better than it can guess this) cannot approve a grant
                # on behalf of a logged-in owner.
                "csrf": secrets.token_urlsafe(24),
                "redirect_uri": str(params.redirect_uri),
                "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                "code_challenge": params.code_challenge,
                "state": params.state,
                "scopes": params.scopes or [DEFAULT_SCOPE],
                "resource": params.resource,
                "client_name": client.client_name or str(client.client_id),
            },
        )
        return f"{self.issuer_url}{CONSENT_PATH}?request_id={request_id}"

    def issue_code(self, pending: dict) -> str:
        """Mint a single-use authorization code for an approved request."""
        code = secrets.token_urlsafe(32)
        self.store.put_code(code, pending["client_id"], pending)
        return code

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        row = self.store.get_code(authorization_code)
        if row is None or row["client_id"] != str(client.client_id):
            return None
        if row["used_at"] is not None:
            # A replayed code means the first exchange leaked. RFC 6749
            # §10.5 / OAuth 2.1 §4.1.3: revoke everything it produced.
            if row["grant_id"]:
                self.store.revoke_grant(row["grant_id"])
            return None
        params = json.loads(row["params_json"])
        return AuthorizationCode(
            code=authorization_code,
            scopes=params.get("scopes") or [DEFAULT_SCOPE],
            expires_at=float(row["expires_at"]),
            client_id=row["client_id"],
            code_challenge=params["code_challenge"],
            redirect_uri=AnyUrl(params["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(
                params.get("redirect_uri_provided_explicitly", True)
            ),
            resource=params.get("resource"),
        )

    # -- tokens --

    def _mint_pair(
        self,
        *,
        grant_id: str,
        client_id: str,
        scopes: list[str],
        resource: str | None,
    ) -> OAuthToken:
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        now = _now()
        self.store.put_token(
            access,
            kind="access",
            grant_id=grant_id,
            client_id=client_id,
            scopes=scopes,
            resource=resource,
            expires_at=now + ACCESS_TOKEN_TTL,
        )
        self.store.put_token(
            refresh,
            kind="refresh",
            grant_id=grant_id,
            client_id=client_id,
            scopes=scopes,
            resource=resource,
            expires_at=now + REFRESH_TOKEN_TTL,
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        grant_id = secrets.token_urlsafe(12)
        if not self.store.claim_code(authorization_code.code, grant_id):
            # Somebody else claimed this code between the SDK's load and
            # here — i.e. it leaked and is being raced. Kill whatever the
            # winner got (RFC 6749 §10.5) and hand this caller nothing.
            row = self.store.get_code(authorization_code.code)
            if row is not None and row["grant_id"]:
                self.store.revoke_grant(row["grant_id"])
            logger.warning(
                "authorization code replay for client %s — grant revoked",
                client.client_id,
            )
            raise TokenError(
                error="invalid_grant",
                error_description="authorization code has already been used",
            )
        return self._mint_pair(
            grant_id=grant_id,
            client_id=str(client.client_id),
            scopes=authorization_code.scopes,
            resource=authorization_code.resource,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        row = self.store.get_token(refresh_token, "refresh")
        if row is None:
            # Not live — but if we still hold the rotated original, this is
            # a replay of a token somebody kept a copy of. Revoke the family.
            spent = self.store.get_token(refresh_token, REFRESH_USED)
            if spent is not None:
                logger.warning(
                    "refresh token replay for client %s — grant %s revoked",
                    client.client_id, spent["grant_id"],
                )
                self.store.revoke_grant(spent["grant_id"])
            return None
        if row["client_id"] != str(client.client_id):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=(row["scopes"] or "").split() or [DEFAULT_SCOPE],
            expires_at=int(row["expires_at"]) if row["expires_at"] else None,
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        # Rotation: the presented refresh token is consumed here, in one
        # claim, and the pair that replaces it stays inside the same grant.
        # The old code looked the row up, then deleted it, then fell back to
        # a *freshly invented* grant id when the lookup missed — which turned
        # a lost race (or a replay) into a brand-new grant nothing could
        # revoke. The access token issued alongside is left to expire on its
        # own: killing it would cut an in-flight SSE stream mid-read.
        row = self.store.claim_refresh_token(refresh_token.token)
        if row is None:
            spent = self.store.get_token(refresh_token.token, REFRESH_USED)
            if spent is not None:
                self.store.revoke_grant(spent["grant_id"])
            logger.warning(
                "refresh token already consumed for client %s", client.client_id
            )
            raise TokenError(
                error="invalid_grant",
                error_description="refresh token has already been used",
            )
        return self._mint_pair(
            grant_id=row["grant_id"],
            client_id=str(client.client_id),
            scopes=scopes or refresh_token.scopes,
            resource=row["resource"],
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.store.get_token(token, "access")
        if row is None:
            return None
        expires_at = row["expires_at"]
        if expires_at is not None and float(expires_at) < _now():
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=(row["scopes"] or "").split() or [DEFAULT_SCOPE],
            expires_at=int(expires_at) if expires_at else None,
            resource=row["resource"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """RFC 7009 — revoking either half kills the whole grant."""
        kind = "access" if isinstance(token, AccessToken) else "refresh"
        row = self.store.get_token(token.token, kind)
        if row is None:  # pragma: no cover — handler only calls us on a hit
            return
        self.store.revoke_grant(row["grant_id"])

    # -- resource-server side --

    async def verify_bearer(self, token: str) -> bool:
        """True when ``token`` is a live access token *for this resource*.

        RFC 8707 / MCP: a token minted with a ``resource`` indicator is
        bound to that audience. Ignoring it, as this used to, means a token
        the owner issued to some other MCP server — one the attacker runs,
        one the same authorization server also serves — is accepted here.
        A token carrying no indicator is accepted: plenty of clients still
        do not send one, and this server has exactly one resource.
        """
        access = await self.load_access_token(token)
        if access is None:
            return False
        audience = getattr(access, "resource", None)
        if not audience or not self.resource_url:
            return True
        if str(audience).rstrip("/") == self.resource_url.rstrip("/"):
            return True
        logger.warning(
            "bearer token rejected: minted for %s, this resource is %s",
            audience, self.resource_url,
        )
        return False

    # -- consent rate limiting --

    def note_owner_code_failure(self, host: str) -> int:
        """Record one failed consent from ``host``; return failures in window."""
        if not host:
            return 0
        now = _now()
        recent = [
            stamp
            for stamp in self._ip_failures.get(host, [])
            if now - stamp < OWNER_CODE_FAILURE_WINDOW
        ]
        recent.append(now)
        self._ip_failures[host] = recent
        if len(self._ip_failures) > 1024:  # pragma: no cover — bounded memory
            for key in [
                k for k, v in self._ip_failures.items()
                if not v or now - v[-1] >= OWNER_CODE_FAILURE_WINDOW
            ]:
                self._ip_failures.pop(key, None)
        return len(recent)

    def owner_code_locked_out(self, host: str) -> bool:
        """True when ``host`` has burned through its failure budget."""
        if not host:
            return False
        now = _now()
        recent = [
            stamp
            for stamp in self._ip_failures.get(host, [])
            if now - stamp < OWNER_CODE_FAILURE_WINDOW
        ]
        self._ip_failures[host] = recent
        return len(recent) >= MAX_OWNER_CODE_FAILURES_PER_IP


# ── Consent page ──

_CONSENT_CSS = """
:root { color-scheme: light dark; }
body { font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
       max-width: 30rem; margin: 4rem auto; padding: 0 1.25rem; }
h1 { font-size: 1.35rem; margin-bottom: .25rem; }
.sub { opacity: .7; font-size: .9rem; margin-top: 0; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: .35rem .75rem;
     margin: 1.5rem 0; font-size: .9rem; }
dt { opacity: .6; }
dd { margin: 0; word-break: break-all; }
label { display: block; font-size: .9rem; margin-bottom: .35rem; }
input { width: 100%; padding: .6rem .7rem; font-size: 1rem; box-sizing: border-box;
        border: 1px solid rgba(128,128,128,.5); border-radius: .4rem;
        background: transparent; color: inherit; }
.row { display: flex; gap: .6rem; margin-top: 1.1rem; }
button { flex: 1; padding: .65rem 1rem; font-size: 1rem; border-radius: .4rem;
         border: 1px solid rgba(128,128,128,.5); cursor: pointer; }
button.primary { background: #2f6fed; border-color: #2f6fed; color: #fff; }
.err { color: #c0392b; font-size: .9rem; margin-top: .8rem; }
.hint { opacity: .6; font-size: .8rem; margin-top: 2rem; }
"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{escape(title)}</title><style>{_CONSENT_CSS}</style></head>"
        f"<body>{body}</body></html>",
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def _consent_form(
    request_id: str,
    pending: dict,
    error: str = "",
    status: int = 200,
    hostname: str = "",
):
    scopes = " ".join(pending.get("scopes") or [DEFAULT_SCOPE])
    client = str(pending.get("client_name", "") or "This app")
    # ``client`` and ``hostname`` are attacker-influencable (a client picks
    # its own ``client_name`` at registration; the Host header rides the
    # request), so both are escaped before they touch the page.
    where = f" on {escape(hostname)}" if hostname else ""
    body = f"""
    <h1>Authorize {escape(client)}</h1>
    <p class="sub">{escape(client)} wants permission to read and add to your
    personal memory{where}. Only approve this if you started this yourself,
    just now.</p>
    <dl>
      <dt>App</dt><dd>{escape(str(pending.get("client_name", "")))}</dd>
      <dt>Sends you to</dt><dd>{escape(str(pending.get("redirect_uri", "")))}</dd>
      <dt>Access</dt><dd>{escape(scopes)}</dd>
    </dl>
    <form method="post" action="{CONSENT_PATH}">
      <input type="hidden" name="request_id" value="{escape(request_id)}">
      <input type="hidden" name="csrf" value="{escape(str(pending.get("csrf", "")))}">
      <label for="owner_code">Owner code</label>
      <input id="owner_code" name="owner_code" type="password" autocomplete="off"
             autofocus required>
      <div class="row">
        <button type="submit" name="action" value="deny">Deny</button>
        <button type="submit" name="action" value="approve" class="primary">Approve</button>
      </div>
      {f'<p class="err">{escape(error)}</p>' if error else ''}
    </form>
    <p class="hint">Don't have the owner code? On the Mac or PC running Memee,
    open Terminal and run <code>memee connector code</code> — it prints the
    code to type here.</p>
    """
    return _page("Memee — authorize", body, status)


def build_consent_routes(provider: MemeeOAuthProvider) -> list[Route]:
    """The one piece of the flow the MCP SDK leaves to the implementer.

    ``GET /consent`` renders the approval form for a parked authorization
    request; ``POST /consent`` checks the owner code in constant time and
    either mints a code and redirects, or bounces back with an error. The
    ``state`` parameter is carried through untouched in both directions.

    Three things guard the POST, because dynamic registration means anyone
    who knows the URL can park a request of their own and start typing:

    * the anti-CSRF token minted with the pending request, so another
      origin cannot make the owner's browser approve a connector for it;
    * a per-request attempt counter — five misses and the parked request
      is gone, which is a rate limit an attacker cannot wait out;
    * a per-address counter and a fixed delay on failure, so a script
      that keeps re-registering still pays for every guess.
    """

    # The tailnet hostname the owner recognises, shown on the consent page
    # so a non-technical user can sanity-check *which* machine they are
    # granting access to. Derived once from the issuer.
    issuer_host = urlparse(provider.issuer_url).netloc

    async def consent_get(request: Request) -> Response:
        request_id = request.query_params.get("request_id", "")
        pending = provider.store.take_pending(request_id, consume=False)
        if pending is None:
            return _page(
                "Memee — request expired",
                "<h1>Request expired</h1><p class='sub'>Start the connection "
                "again from your client.</p>",
                status=400,
            )
        return _consent_form(request_id, pending, hostname=issuer_host)

    async def consent_post(request: Request) -> Response:
        form = await request.form()
        request_id = str(form.get("request_id") or "")
        action = str(form.get("action") or "approve")
        presented = str(form.get("owner_code") or "")
        host = getattr(request.client, "host", "") or ""

        if provider.owner_code_locked_out(host):
            logger.warning("consent locked out for %s", host or "unknown client")
            return _page(
                "Memee — too many attempts",
                "<h1>Too many attempts</h1><p class='sub'>Wait a few minutes "
                "and start the connection again from your client.</p>",
                status=429,
            )

        pending = provider.store.take_pending(request_id, consume=False)
        if pending is None:
            return _page(
                "Memee — request expired",
                "<h1>Request expired</h1><p class='sub'>Start the connection "
                "again from your client.</p>",
                status=400,
            )

        expected_csrf = str(pending.get("csrf") or "")
        if not expected_csrf or not hmac.compare_digest(
            str(form.get("csrf") or "").encode(), expected_csrf.encode()
        ):
            # Either a cross-origin forgery or a form from a previous
            # process. Neither should be able to approve anything.
            logger.warning("consent POST with a bad CSRF token from %s", host or "?")
            return _page(
                "Memee — stale form",
                "<h1>Stale form</h1><p class='sub'>Reload the consent page "
                "from your client and try again.</p>",
                status=400,
            )

        if action == "deny":
            provider.store.take_pending(request_id, consume=True)
            return RedirectResponse(
                construct_redirect_uri(
                    pending["redirect_uri"],
                    error="access_denied",
                    error_description="The owner denied the request.",
                    state=pending.get("state"),
                ),
                status_code=302,
                headers={"Cache-Control": "no-store"},
            )

        if not verify_owner_code(presented, provider.owner_code):
            # No detail about *why* and no echo of the input — but the miss
            # is counted, delayed and logged. The pending request survives a
            # typo; it does not survive MAX_OWNER_CODE_ATTEMPTS of them.
            attempts = provider.store.fail_pending(
                request_id, MAX_OWNER_CODE_ATTEMPTS
            )
            per_ip = provider.note_owner_code_failure(host)
            logger.warning(
                "owner code rejected (attempt %d/%d, %d from %s)",
                attempts, MAX_OWNER_CODE_ATTEMPTS, per_ip, host or "unknown client",
            )
            if OWNER_CODE_FAIL_DELAY:
                await asyncio.sleep(OWNER_CODE_FAIL_DELAY)
            if attempts >= MAX_OWNER_CODE_ATTEMPTS:
                return _page(
                    "Memee — too many attempts",
                    "<h1>Too many attempts</h1><p class='sub'>This request has "
                    "been cancelled. Start the connection again from your "
                    "client.</p>",
                    status=403,
                )
            return _consent_form(
                request_id, pending, error="Incorrect owner code.", status=403,
                hostname=issuer_host,
            )

        pending = provider.store.take_pending(request_id, consume=True)
        if pending is None:  # pragma: no cover — raced with expiry
            return _page("Memee — request expired", "<h1>Request expired</h1>", 400)

        code = provider.issue_code(pending)
        return RedirectResponse(
            construct_redirect_uri(
                pending["redirect_uri"], code=code, state=pending.get("state")
            ),
            status_code=302,
            headers={"Cache-Control": "no-store"},
        )

    return [
        Route(CONSENT_PATH, endpoint=consent_get, methods=["GET"]),
        Route(CONSENT_PATH, endpoint=consent_post, methods=["POST"]),
    ]


# ── Route assembly ──


def build_oauth_routes(
    provider: MemeeOAuthProvider, *, issuer_url: str, resource_url: str
) -> list[Route]:
    """Every OAuth route the server exposes, SDK-provided where possible.

    * ``/.well-known/oauth-authorization-server`` (RFC 8414),
      ``/authorize``, ``/token``, ``/register``, ``/revoke`` — SDK.
    * ``/.well-known/oauth-protected-resource/<path>`` (RFC 9728) — SDK.
    * ``/consent`` — ours (see :func:`build_consent_routes`).

    One alias is added by hand: some clients look for the authorization
    server metadata *under the resource path*
    (``/.well-known/oauth-authorization-server/mcp``) rather than at the
    issuer root. Serving the same document at both costs one route and
    saves a support round-trip.
    """
    issuer = AnyHttpUrl(issuer_url)
    # The audience ``verify_bearer`` enforces. Assembly is the only place
    # that knows it — the provider may have been built by a test or an
    # embedder that never saw the resource path.
    provider.resource_url = resource_url.rstrip("/")
    routes = create_auth_routes(
        provider=provider,  # type: ignore[arg-type]
        issuer_url=issuer,
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            # No registration-time scope allowlist: Claude and ChatGPT both
            # register with whatever they read from our metadata, and a
            # mismatch there would fail the connector with a 400 nobody can
            # debug. Scopes are still bound to the client at /authorize.
            valid_scopes=None,
            default_scopes=[DEFAULT_SCOPE],
        ),
        revocation_options=RevocationOptions(enabled=True),
    )
    routes.extend(
        create_protected_resource_routes(
            resource_url=AnyHttpUrl(resource_url),
            authorization_servers=[issuer],
        )
    )

    # Path-suffixed alias for the AS metadata (see docstring).
    as_metadata = next(
        r for r in routes if r.path == "/.well-known/oauth-authorization-server"
    )
    resource_path = urlparse(resource_url).path.rstrip("/")
    if resource_path:
        routes.append(
            Route(
                f"/.well-known/oauth-authorization-server{resource_path}",
                endpoint=as_metadata.app,
                methods=["GET", "OPTIONS"],
            )
        )

    routes.extend(build_consent_routes(provider))
    return routes
