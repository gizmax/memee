"""Wave 3.1 — OAuth 2.1 on the streamable-HTTP transport.

Everything here runs against the real ASGI app through Starlette's
``TestClient``: no sockets, no browser, no subprocess. The full flow a
Claude.ai or ChatGPT connector performs is executed programmatically —
discover metadata, register dynamically, authorize with PKCE and the
owner code, exchange the code, speak MCP with the access token, rotate
the refresh token, revoke — plus the ways each of those steps can go
wrong.

The suite leans on the autouse ``_isolate_home`` fixture in
``conftest.py``: ``~/.memee/oauth-state.sqlite`` and
``~/.memee/oauth-owner-code`` land in a per-test tmp home, so the
developer's real store is never touched.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from memee import oauth
from memee import serve_http as sh

ISSUER = "https://memee-test.ts.net"
SECRET = "s3cret-path-token"
TOKEN = "test-token-123"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


# ── Fixtures and helpers ──


@pytest.fixture(autouse=True)
def _no_consent_delay(monkeypatch):
    """The anti-guessing delay is real; paying it 40 times here is not.

    ``test_owner_code_failure_is_slowed_down`` puts it back to check it.
    """
    monkeypatch.setattr(oauth, "OWNER_CODE_FAIL_DELAY", 0)
    return monkeypatch


@pytest.fixture
def clean_env(monkeypatch):
    """No ambient transport env vars from the developer's shell."""
    for var in (
        sh.TOKEN_ENV,
        sh.PATH_SECRET_ENV,
        sh.ALLOWED_HOSTS_ENV,
        sh.PUBLIC_URL_ENV,
        oauth.OWNER_CODE_ENV,
        "MEMEE_HOME",
    ):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def _app(**kwargs):
    kwargs.setdefault("allowed_hosts", ["testserver"])
    return sh.build_http_app(**kwargs)


def _pkce() -> tuple[str, str]:
    """(verifier, S256 challenge)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _register(client: TestClient, **overrides) -> dict:
    payload = {
        "redirect_uris": [REDIRECT],
        "client_name": "Claude",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "client_secret_post",
    }
    payload.update(overrides)
    resp = client.post("/register", json=payload)
    return {"status": resp.status_code, "body": resp.json()}


def _authorize(client: TestClient, client_id: str, challenge: str, state="xyz-state"):
    """GET /authorize → the consent URL the SDK redirects the browser to."""
    resp = client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302, resp.text
    location = resp.headers["location"]
    assert location.startswith(ISSUER + oauth.CONSENT_PATH), location
    parsed = urlparse(location)
    return parsed.path + "?" + parsed.query, parse_qs(parsed.query)["request_id"][0]


def _csrf(client: TestClient, request_id: str) -> str:
    """Scrape the anti-CSRF token out of the consent form, as a browser would."""
    page = client.get(f"{oauth.CONSENT_PATH}?request_id={request_id}")
    match = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert match, "the consent form must carry a CSRF token"
    return match.group(1)


def _consent(
    client: TestClient,
    request_id: str,
    owner_code: str,
    action="approve",
    csrf: str | None = None,
):
    return client.post(
        oauth.CONSENT_PATH,
        data={
            "request_id": request_id,
            "owner_code": owner_code,
            "action": action,
            "csrf": _csrf(client, request_id) if csrf is None else csrf,
        },
        follow_redirects=False,
    )


def _code_from(resp) -> str:
    """Pull ``code`` out of the consent redirect back to the client."""
    assert resp.status_code == 302, resp.text
    query = parse_qs(urlparse(resp.headers["location"]).query)
    assert query["state"] == ["xyz-state"], "state must survive the round trip"
    return query["code"][0]


def _exchange(client: TestClient, reg: dict, code: str, verifier: str):
    return client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": reg["client_id"],
            "client_secret": reg["client_secret"],
            "code_verifier": verifier,
        },
    )


def _full_flow(client: TestClient, owner_code: str) -> tuple[dict, dict]:
    """register → authorize → consent → token. Returns (client_reg, tokens)."""
    reg = _register(client)["body"]
    verifier, challenge = _pkce()
    _, request_id = _authorize(client, reg["client_id"], challenge)
    code = _code_from(_consent(client, request_id, owner_code))
    resp = _exchange(client, reg, code, verifier)
    assert resp.status_code == 200, resp.text
    return reg, resp.json()


def _initialize(client: TestClient, path: str, headers: dict | None = None):
    return client.post(
        path,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "pytest-client", "version": "1.0"},
            },
        },
        headers={
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        },
    )


# ── Configuration ──


def test_public_url_resolution(clean_env):
    assert sh.resolve_public_url("https://host.ts.net/") == "https://host.ts.net"
    assert sh.resolve_public_url("") == ""
    clean_env.setenv(sh.PUBLIC_URL_ENV, "https://from-env.ts.net")
    assert sh.resolve_public_url() == "https://from-env.ts.net"
    assert sh.resolve_public_url("https://flag.ts.net") == "https://flag.ts.net"
    # http is fine on loopback, for local development.
    assert sh.resolve_public_url("http://localhost:7877") == "http://localhost:7877"


@pytest.mark.parametrize(
    "bad",
    [
        "http://public.example.com",  # plaintext off-loopback
        "ftp://host.ts.net",
        "host.ts.net",  # no scheme
        "https://host.ts.net/mcp",  # issuer must have no path
        "https://host.ts.net?x=1",
    ],
)
def test_public_url_rejects_unusable_values(clean_env, bad):
    with pytest.raises(sh.TransportConfigError):
        sh.resolve_public_url(bad)


def test_public_url_host_joins_the_allowlist(clean_env):
    """Otherwise every Funnel request 421s and nobody knows why."""
    allowed = sh.resolve_allowed_hosts(
        "127.0.0.1", 7877, "", public_url="https://host.ts.net"
    )
    assert "host.ts.net" in allowed and "host.ts.net:*" in allowed


def test_public_url_counts_as_a_bind_guard(clean_env):
    sh.check_bind("100.64.0.1", "", "", "https://host.ts.net")  # no raise
    with pytest.raises(sh.TransportConfigError):
        sh.check_bind("100.64.0.1", "", "", "")


def test_banner_reports_oauth_and_issuer(clean_env):
    line = sh.describe_startup(
        transport="http", host="127.0.0.1", port=7877,
        token="", path_secret="", public_url=ISSUER,
    )
    assert "oauth=yes" in line and f"issuer={ISSUER}" in line
    off = sh.describe_startup(
        transport="http", host="127.0.0.1", port=7877, token="", path_secret="",
    )
    assert "oauth=no" in off


def test_owner_code_is_created_once_with_0600(clean_env):
    path = oauth.owner_code_path()
    assert not path.exists()
    code = oauth.ensure_owner_code()
    assert len(code) >= 16
    assert path.exists()
    assert oauth.stat_mode(path) == 0o600
    # Stable across calls — a regenerated code would break live connectors.
    assert oauth.ensure_owner_code() == code


def test_owner_code_env_override(clean_env):
    clean_env.setenv(oauth.OWNER_CODE_ENV, "an-explicit-owner-code")
    assert oauth.ensure_owner_code() == "an-explicit-owner-code"
    assert not oauth.owner_code_path().exists()
    clean_env.setenv(oauth.OWNER_CODE_ENV, "short")
    with pytest.raises(oauth.OAuthConfigError):
        oauth.ensure_owner_code()


def test_state_db_is_its_own_file(clean_env):
    """Never a table in memee.db — the engine schema is Alembic-parity tested."""
    store = oauth.OAuthStore()
    assert store.path.name == "oauth-state.sqlite"
    assert store.path.parent == oauth.memee_home()
    assert oauth.stat_mode(store.path) == 0o600
    store.close()


# ── Metadata (RFC 8414 + RFC 9728) ──


def test_authorization_server_metadata(clean_env):
    client = TestClient(_app(public_url=ISSUER))
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"].rstrip("/") == ISSUER
    assert meta["authorization_endpoint"] == f"{ISSUER}/authorize"
    assert meta["token_endpoint"] == f"{ISSUER}/token"
    assert meta["registration_endpoint"] == f"{ISSUER}/register"
    assert meta["revocation_endpoint"] == f"{ISSUER}/revoke"
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert set(meta["grant_types_supported"]) == {"authorization_code", "refresh_token"}


def test_authorization_server_metadata_alias_under_resource_path(clean_env):
    """Some clients look for it under /mcp rather than at the issuer root."""
    client = TestClient(_app(public_url=ISSUER))
    root = client.get("/.well-known/oauth-authorization-server").json()
    alias = client.get("/.well-known/oauth-authorization-server/mcp").json()
    assert alias == root


def test_protected_resource_metadata(clean_env):
    client = TestClient(_app(public_url=ISSUER))
    meta = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert meta["resource"] == f"{ISSUER}/mcp"
    assert [a.rstrip("/") for a in meta["authorization_servers"]] == [ISSUER]


def test_401_points_at_the_resource_metadata(clean_env):
    """RFC 9728 §5.1 — the 401 is how a fresh client finds the OAuth server."""
    client = TestClient(_app(public_url=ISSUER))
    resp = client.post("/mcp", json={})
    assert resp.status_code == 401
    header = resp.headers["www-authenticate"]
    assert header.startswith("Bearer")
    assert (
        f'resource_metadata="{ISSUER}/.well-known/oauth-protected-resource/mcp"'
        in header
    )


# ── Dynamic client registration (RFC 7591) ──


def test_dcr_registers_a_client(clean_env):
    client = TestClient(_app(public_url=ISSUER))
    result = _register(client)
    assert result["status"] == 201
    body = result["body"]
    assert body["client_id"] and body["client_secret"]
    assert body["redirect_uris"] == [REDIRECT]
    assert body["scope"] == oauth.DEFAULT_SCOPE


def test_dcr_allows_localhost_http_for_development(clean_env):
    client = TestClient(_app(public_url=ISSUER))
    result = _register(
        client, redirect_uris=["http://localhost:6274/oauth/callback"]
    )
    assert result["status"] == 201


@pytest.mark.parametrize(
    "bad",
    [
        "http://evil.example.com/callback",  # plaintext, off-loopback
        "https://ok.example.com/cb#frag",  # fragment
    ],
)
def test_dcr_rejects_unsafe_redirect_uris(clean_env, bad):
    client = TestClient(_app(public_url=ISSUER))
    result = _register(client, redirect_uris=[bad])
    assert result["status"] == 400
    assert result["body"]["error"] == "invalid_redirect_uri"


def test_dcr_persists_across_app_rebuilds(clean_env):
    """A restart must not orphan a connector that already registered."""
    with TestClient(_app(public_url=ISSUER)) as client:
        reg = _register(client)["body"]
    with TestClient(_app(public_url=ISSUER)) as client:
        _, request_id = _authorize(client, reg["client_id"], _pkce()[1])
        assert request_id


# ── The happy path, end to end ──


def test_full_flow_through_to_mcp_initialize(clean_env):
    owner_code = oauth.ensure_owner_code()
    app = _app(public_url=ISSUER)
    with TestClient(app) as client:
        reg, tokens = _full_flow(client, owner_code)

        assert tokens["token_type"] == "Bearer"
        assert tokens["expires_in"] == oauth.ACCESS_TOKEN_TTL
        assert tokens["refresh_token"]

        resp = _initialize(
            client, "/mcp", {"Authorization": f"Bearer {tokens['access_token']}"}
        )
        assert resp.status_code == 200
        assert resp.headers.get("mcp-session-id")
        assert '"serverInfo"' in resp.text and '"memee"' in resp.text
        assert reg["client_id"]


def test_full_flow_for_a_public_client(clean_env):
    """``token_endpoint_auth_method: none`` — no client secret anywhere."""
    owner_code = oauth.ensure_owner_code()
    with TestClient(_app(public_url=ISSUER)) as client:
        reg = _register(client, token_endpoint_auth_method="none")["body"]
        assert reg.get("client_secret") is None

        verifier, challenge = _pkce()
        _, request_id = _authorize(client, reg["client_id"], challenge)
        code = _code_from(_consent(client, request_id, owner_code))

        resp = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT,
                "client_id": reg["client_id"],
                "code_verifier": verifier,
            },
        )
        assert resp.status_code == 200, resp.text
        assert (
            _initialize(
                client,
                "/mcp",
                {"Authorization": f"Bearer {resp.json()['access_token']}"},
            ).status_code
            == 200
        )


def test_resource_indicator_round_trips(clean_env):
    """RFC 8707: clients name the MCP server they want the token for."""
    owner_code = oauth.ensure_owner_code()
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]
    verifier, challenge = _pkce()
    resp = client.get(
        "/authorize",
        params={
            "client_id": reg["client_id"],
            "redirect_uri": REDIRECT,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz-state",
            "resource": f"{ISSUER}/mcp",
        },
        follow_redirects=False,
    )
    request_id = parse_qs(urlparse(resp.headers["location"]).query)["request_id"][0]
    code = _code_from(_consent(client, request_id, owner_code))
    tokens = _exchange(client, reg, code, verifier).json()

    store = oauth.OAuthStore()
    row = store.get_token(tokens["access_token"], "access")
    assert row["resource"] == f"{ISSUER}/mcp"
    store.close()


def test_consent_page_shows_client_and_asks_for_the_owner_code(clean_env):
    owner_code = oauth.ensure_owner_code()
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]
    consent_url, request_id = _authorize(client, reg["client_id"], _pkce()[1])
    page = client.get(consent_url)
    assert page.status_code == 200
    assert "Claude" in page.text
    assert "owner_code" in page.text
    # The secret itself must never be rendered into the page.
    assert owner_code not in page.text
    assert request_id in page.text


def test_consent_page_escapes_client_supplied_text(clean_env):
    """``client_name`` comes from an unauthenticated DCR call."""
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client, client_name="<img src=x onerror=alert(1)>")["body"]
    consent_url, _ = _authorize(client, reg["client_id"], _pkce()[1])
    page = client.get(consent_url).text
    assert "<img src=x" not in page
    assert "&lt;img src=x onerror=alert(1)&gt;" in page


def test_tokens_are_stored_only_as_hashes(clean_env):
    """A stolen state file must not be replayable."""
    owner_code = oauth.ensure_owner_code()
    with TestClient(_app(public_url=ISSUER)) as client:
        _, tokens = _full_flow(client, owner_code)
    raw = oauth.state_db_path().read_bytes()
    assert tokens["access_token"].encode() not in raw
    assert tokens["refresh_token"].encode() not in raw
    assert hashlib.sha256(tokens["access_token"].encode()).hexdigest().encode() in raw


def test_refresh_rotation(clean_env):
    owner_code = oauth.ensure_owner_code()
    with TestClient(_app(public_url=ISSUER)) as client:
        reg, tokens = _full_flow(client, owner_code)

        resp = client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": reg["client_id"],
                "client_secret": reg["client_secret"],
            },
        )
        assert resp.status_code == 200, resp.text
        rotated = resp.json()
        assert rotated["access_token"] != tokens["access_token"]
        assert rotated["refresh_token"] != tokens["refresh_token"]

        # The new access token works…
        assert (
            _initialize(
                client, "/mcp", {"Authorization": f"Bearer {rotated['access_token']}"}
            ).status_code
            == 200
        )
        # …and the spent refresh token is gone for good.
        replay = client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": reg["client_id"],
                "client_secret": reg["client_secret"],
            },
        )
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"


def test_revocation_kills_the_whole_grant(clean_env):
    owner_code = oauth.ensure_owner_code()
    with TestClient(_app(public_url=ISSUER)) as client:
        reg, tokens = _full_flow(client, owner_code)
        assert (
            _initialize(
                client, "/mcp", {"Authorization": f"Bearer {tokens['access_token']}"}
            ).status_code
            == 200
        )

        resp = client.post(
            "/revoke",
            data={
                "token": tokens["access_token"],
                "client_id": reg["client_id"],
                "client_secret": reg["client_secret"],
            },
        )
        assert resp.status_code == 200

        assert (
            _initialize(
                client, "/mcp", {"Authorization": f"Bearer {tokens['access_token']}"}
            ).status_code
            == 401
        )
        # RFC 7009: revoking one half SHOULD take the other with it.
        refresh = client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": reg["client_id"],
                "client_secret": reg["client_secret"],
            },
        )
        assert refresh.status_code == 400


# ── The ways it can go wrong ──


def test_wrong_owner_code_does_not_issue_a_code(clean_env):
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]
    _, request_id = _authorize(client, reg["client_id"], _pkce()[1])

    resp = _consent(client, request_id, "definitely-not-the-code")
    assert resp.status_code == 403
    assert "location" not in resp.headers
    assert "Incorrect owner code" in resp.text

    # The pending request survives, so a typo is recoverable.
    good = _consent(client, request_id, oauth.ensure_owner_code())
    assert good.status_code == 302


def test_deny_button_redirects_with_access_denied(clean_env):
    owner_code = oauth.ensure_owner_code()
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]
    _, request_id = _authorize(client, reg["client_id"], _pkce()[1])

    resp = _consent(client, request_id, owner_code, action="deny")
    assert resp.status_code == 302
    query = parse_qs(urlparse(resp.headers["location"]).query)
    assert query["error"] == ["access_denied"]
    assert query["state"] == ["xyz-state"]


def test_authorize_requires_pkce(clean_env):
    """No code_challenge → the SDK refuses before we ever see the request."""
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]
    resp = client.get(
        "/authorize",
        params={
            "client_id": reg["client_id"],
            "redirect_uri": REDIRECT,
            "response_type": "code",
            "state": "xyz-state",
        },
        follow_redirects=False,
    )
    # Redirected back to the client with an error, not a consent page.
    assert resp.status_code == 302
    query = parse_qs(urlparse(resp.headers["location"]).query)
    assert query["error"] == ["invalid_request"]
    assert "code" not in query


def test_wrong_pkce_verifier_is_rejected(clean_env):
    owner_code = oauth.ensure_owner_code()
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]
    _, challenge = _pkce()
    _, request_id = _authorize(client, reg["client_id"], challenge)
    code = _code_from(_consent(client, request_id, owner_code))

    resp = _exchange(client, reg, code, secrets.token_urlsafe(48))
    assert resp.status_code == 400
    body = resp.json()
    assert body["error"] == "invalid_grant"
    assert "code_verifier" in body["error_description"]


def test_code_is_single_use_and_replay_revokes_the_grant(clean_env):
    owner_code = oauth.ensure_owner_code()
    with TestClient(_app(public_url=ISSUER)) as client:
        reg = _register(client)["body"]
        verifier, challenge = _pkce()
        _, request_id = _authorize(client, reg["client_id"], challenge)
        code = _code_from(_consent(client, request_id, owner_code))

        first = _exchange(client, reg, code, verifier)
        assert first.status_code == 200
        access = first.json()["access_token"]

        second = _exchange(client, reg, code, verifier)
        assert second.status_code == 400
        assert second.json()["error"] == "invalid_grant"

        # OAuth 2.1 §4.1.3: a replayed code means the first one leaked.
        assert (
            _initialize(client, "/mcp", {"Authorization": f"Bearer {access}"}).status_code
            == 401
        )


def test_code_belonging_to_another_client_is_not_accepted(clean_env):
    owner_code = oauth.ensure_owner_code()
    client = TestClient(_app(public_url=ISSUER))
    victim = _register(client)["body"]
    attacker = _register(client, client_name="Attacker")["body"]

    verifier, challenge = _pkce()
    _, request_id = _authorize(client, victim["client_id"], challenge)
    code = _code_from(_consent(client, request_id, owner_code))

    resp = _exchange(client, attacker, code, verifier)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"


def test_expired_authorization_code(clean_env, monkeypatch):
    """Codes minted more than AUTH_CODE_TTL ago are dead on arrival."""
    owner_code = oauth.ensure_owner_code()
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]
    verifier, challenge = _pkce()
    _, request_id = _authorize(client, reg["client_id"], challenge)

    # Mint the code far enough in the past that its TTL has already run out.
    real_now = time.time()
    monkeypatch.setattr(oauth, "_now", lambda: real_now - 10 * oauth.AUTH_CODE_TTL)
    code = _code_from(_consent(client, request_id, owner_code))
    monkeypatch.setattr(oauth, "_now", lambda: real_now)

    resp = _exchange(client, reg, code, verifier)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"
    assert "expired" in resp.json()["error_description"]


def test_expired_access_token_is_a_401(clean_env, monkeypatch):
    owner_code = oauth.ensure_owner_code()
    with TestClient(_app(public_url=ISSUER)) as client:
        _, tokens = _full_flow(client, owner_code)
        header = {"Authorization": f"Bearer {tokens['access_token']}"}
        assert _initialize(client, "/mcp", header).status_code == 200

        future = time.time() + 2 * oauth.ACCESS_TOKEN_TTL
        monkeypatch.setattr(oauth, "_now", lambda: future)
        assert _initialize(client, "/mcp", header).status_code == 401


def test_garbage_bearer_token_is_a_401(clean_env):
    client = TestClient(_app(public_url=ISSUER))
    resp = _initialize(client, "/mcp", {"Authorization": "Bearer not-a-real-token"})
    assert resp.status_code == 401


def test_expired_state_is_cleaned_up_at_startup(clean_env, monkeypatch):
    store = oauth.OAuthStore()
    store.put_pending("req-1", "client-1", {"redirect_uri": REDIRECT})
    store.put_code("a-code", "client-1", {"code_challenge": "x"})
    assert store.take_pending("req-1", consume=False) is not None
    store.close()

    monkeypatch.setattr(
        oauth, "_now", lambda: time.time() + 10 * oauth.REFRESH_TOKEN_TTL
    )
    fresh = oauth.OAuthStore()  # cleanup runs in the constructor
    assert fresh.take_pending("req-1", consume=False) is None
    assert fresh.get_code("a-code") is None
    fresh.close()


# ── Dynamic registration is unauthenticated, so it is bounded ──


def test_register_refuses_an_oversized_client_name(clean_env):
    """300 of these used to be 60 MB of state file. /register is public."""
    client = TestClient(_app(public_url=ISSUER))
    result = _register(client, client_name="A" * 200_000)

    assert result["status"] == 400
    assert result["body"]["error"] == "invalid_client_metadata"
    store = oauth.OAuthStore()
    assert store.count_clients() == 0, "a refused registration must not be stored"
    store.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"client_uri": "https://e.example/" + "u" * oauth.MAX_CLIENT_URI_LEN},
        {"redirect_uris": [REDIRECT + "?p=" + "x" * oauth.MAX_REDIRECT_URI_LEN]},
        {"redirect_uris": [f"{REDIRECT}?n={i}" for i in range(oauth.MAX_REDIRECT_URIS + 1)]},
    ],
)
def test_register_refuses_oversized_metadata(clean_env, overrides):
    client = TestClient(_app(public_url=ISSUER))
    assert _register(client, **overrides)["status"] == 400


def test_register_is_capped_and_evicts_idle_registrations(clean_env, monkeypatch):
    monkeypatch.setattr(oauth, "MAX_CLIENTS", 3)
    client = TestClient(_app(public_url=ISSUER))
    for i in range(5):
        assert _register(client, client_name=f"client-{i}")["status"] == 201

    store = oauth.OAuthStore()
    assert store.count_clients() <= 3, "the store must not grow past the cap"
    store.close()


def test_a_client_holding_a_token_is_never_evicted(clean_env, monkeypatch):
    """Eviction takes junk registrations, not the connector that is working."""
    owner_code = oauth.ensure_owner_code()
    monkeypatch.setattr(oauth, "MAX_CLIENTS", 3)
    client = TestClient(_app(public_url=ISSUER))
    reg, _ = _full_flow(client, owner_code)

    for i in range(6):
        _register(client, client_name=f"junk-{i}")

    store = oauth.OAuthStore()
    assert store.get_client(reg["client_id"]) is not None
    store.close()


def test_idle_registrations_are_swept_after_their_ttl(clean_env, monkeypatch):
    from mcp.shared.auth import OAuthClientInformationFull

    store = oauth.OAuthStore()
    store.put_client(
        OAuthClientInformationFull(client_id="idle-one", redirect_uris=[REDIRECT])
    )
    assert store.count_clients() == 1

    # Still there a minute later; gone once the TTL has passed.
    monkeypatch.setattr(oauth, "_now", lambda: time.time() + 60)
    store.cleanup_expired()
    assert store.count_clients() == 1

    monkeypatch.setattr(oauth, "_now", lambda: time.time() + 2 * oauth.UNUSED_CLIENT_TTL)
    store.cleanup_expired()
    assert store.count_clients() == 0
    store.close()


def test_cleanup_runs_on_traffic_not_only_at_startup(clean_env, monkeypatch):
    """The box may not restart for months; /register must tidy after itself."""
    client = TestClient(_app(public_url=ISSUER))
    _register(client, client_name="stale")

    monkeypatch.setattr(
        oauth, "_now", lambda: time.time() + 2 * oauth.UNUSED_CLIENT_TTL
    )
    _register(client, client_name="fresh")

    store = oauth.OAuthStore()
    # The stale registration is gone, the one that just arrived is not.
    assert store.count_clients() == 1
    store.close()


# ── The owner code cannot be guessed online ──


def test_owner_code_attempts_are_limited_per_request(clean_env):
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]
    _, request_id = _authorize(client, reg["client_id"], _pkce()[1])
    csrf = _csrf(client, request_id)

    for attempt in range(oauth.MAX_OWNER_CODE_ATTEMPTS - 1):
        resp = _consent(client, request_id, f"wrong-{attempt}", csrf=csrf)
        assert resp.status_code == 403
        assert "Incorrect owner code" in resp.text

    final = _consent(client, request_id, "wrong-last", csrf=csrf)
    assert final.status_code == 403
    assert "Too many attempts" in final.text

    # The parked request is destroyed — the right code cannot revive it.
    revived = _consent(client, request_id, oauth.ensure_owner_code(), csrf=csrf)
    assert revived.status_code == 400
    assert "location" not in revived.headers


def test_owner_code_failures_lock_out_the_address(clean_env, monkeypatch):
    monkeypatch.setattr(oauth, "MAX_OWNER_CODE_FAILURES_PER_IP", 3)
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]

    for _ in range(3):
        _, request_id = _authorize(client, reg["client_id"], _pkce()[1])
        assert _consent(client, request_id, "nope").status_code == 403

    _, request_id = _authorize(client, reg["client_id"], _pkce()[1])
    locked = _consent(client, request_id, oauth.ensure_owner_code(), csrf="anything")
    assert locked.status_code == 429
    assert "location" not in locked.headers


def test_owner_code_failure_is_slowed_down(clean_env, monkeypatch):
    """A fixed cost per guess, paid on the event loop, not by the whole server."""
    monkeypatch.setattr(oauth, "OWNER_CODE_FAIL_DELAY", 0.25)
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]
    _, request_id = _authorize(client, reg["client_id"], _pkce()[1])

    started = time.monotonic()
    assert _consent(client, request_id, "wrong").status_code == 403
    assert time.monotonic() - started >= 0.25


def test_generated_owner_code_length_floor(clean_env):
    assert oauth._MIN_OWNER_CODE_LEN >= 16
    clean_env.setenv(oauth.OWNER_CODE_ENV, "x" * (oauth._MIN_OWNER_CODE_LEN - 1))
    with pytest.raises(oauth.OAuthConfigError):
        oauth.ensure_owner_code()
    clean_env.setenv(oauth.OWNER_CODE_ENV, "x" * oauth._MIN_OWNER_CODE_LEN)
    assert oauth.ensure_owner_code() == "x" * oauth._MIN_OWNER_CODE_LEN


def test_consent_post_needs_the_form_it_was_served(clean_env):
    """Anti-CSRF: a POST forged from another origin approves nothing."""
    owner_code = oauth.ensure_owner_code()
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]
    _, request_id = _authorize(client, reg["client_id"], _pkce()[1])

    for forged in ("", "not-the-token"):
        resp = _consent(client, request_id, owner_code, csrf=forged)
        assert resp.status_code == 400
        assert "Stale form" in resp.text
        assert "location" not in resp.headers

    # The real form still works — the owner is not locked out by the forgery.
    assert _consent(client, request_id, owner_code).status_code == 302


def test_consent_form_carries_a_fresh_csrf_token(clean_env):
    client = TestClient(_app(public_url=ISSUER))
    reg = _register(client)["body"]
    _, first = _authorize(client, reg["client_id"], _pkce()[1])
    _, second = _authorize(client, reg["client_id"], _pkce()[1])
    assert _csrf(client, first) != _csrf(client, second)


# ── One code, one grant (adversarial review #9) ──


def test_a_code_can_only_be_claimed_once(clean_env):
    """Check-then-mark used to be two lock acquisitions; now it is one UPDATE."""
    store = oauth.OAuthStore()
    store.put_code("the-code", "client-1", {"code_challenge": "x"})

    assert store.claim_code("the-code", "grant-a") is True
    assert store.claim_code("the-code", "grant-b") is False
    assert store.get_code("the-code")["grant_id"] == "grant-a"
    store.close()


def test_racing_token_requests_produce_exactly_one_grant(clean_env):
    import threading

    store = oauth.OAuthStore()
    store.put_code("raced-code", "client-1", {"code_challenge": "x"})
    winners: list[bool] = []
    barrier = threading.Barrier(8)

    def claim(index: int) -> None:
        barrier.wait()
        winners.append(store.claim_code("raced-code", f"grant-{index}"))

    threads = [threading.Thread(target=claim, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert winners.count(True) == 1, "two grants from one code"
    store.close()


def test_refresh_token_replay_revokes_the_whole_grant(clean_env):
    owner_code = oauth.ensure_owner_code()
    with TestClient(_app(public_url=ISSUER)) as client:
        reg, tokens = _full_flow(client, owner_code)
        body = {
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": reg["client_id"],
            "client_secret": reg["client_secret"],
        }
        rotated = client.post("/token", data=body)
        assert rotated.status_code == 200
        fresh_access = rotated.json()["access_token"]

        # The spent token is presented a second time: reuse detection.
        replay = client.post("/token", data=body)
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"

        # …and everything the rotation produced dies with the grant, rather
        # than a fresh grant being invented for the replay.
        assert (
            _initialize(
                client, "/mcp", {"Authorization": f"Bearer {fresh_access}"}
            ).status_code
            == 401
        )


def test_access_token_minted_for_another_resource_is_refused(clean_env):
    """RFC 8707 audience: a token for someone else's MCP server is not ours."""
    owner_code = oauth.ensure_owner_code()
    with TestClient(_app(public_url=ISSUER)) as client:
        _, tokens = _full_flow(client, owner_code)
        assert (
            _initialize(
                client, "/mcp", {"Authorization": f"Bearer {tokens['access_token']}"}
            ).status_code
            == 200
        )

        store = oauth.OAuthStore()
        store.put_token(
            "foreign-audience-token",
            kind="access",
            grant_id="grant-elsewhere",
            client_id="some-client",
            scopes=[oauth.DEFAULT_SCOPE],
            resource="https://not-this-memee.example/mcp",
            expires_at=time.time() + oauth.ACCESS_TOKEN_TTL,
        )
        store.close()

        assert (
            _initialize(
                client, "/mcp", {"Authorization": "Bearer foreign-audience-token"}
            ).status_code
            == 401
        )


# ── Coexistence with the wave 1.4 guards ──


def test_path_secret_endpoint_survives_oauth_being_switched_on(clean_env):
    """The live mobile connector must not break the day OAuth lands."""
    app = _app(public_url=ISSUER, path_secret=SECRET)
    with TestClient(app) as client:
        # Old URL: knowing it is the credential, exactly as before.
        assert _initialize(client, f"/{SECRET}/mcp").status_code == 200
        # New URL: bearer required.
        assert _initialize(client, "/mcp").status_code == 401


def test_memee_token_still_works_alongside_oauth(clean_env):
    app = _app(public_url=ISSUER, token=TOKEN)
    with TestClient(app) as client:
        assert (
            _initialize(client, "/mcp", {"Authorization": f"Bearer {TOKEN}"}).status_code
            == 200
        )
        assert (
            _initialize(
                client, "/mcp", {"Authorization": "Bearer wrong-token"}
            ).status_code
            == 401
        )


def test_all_three_credentials_accepted_at_once(clean_env):
    """The full matrix: OAuth bearer, MEMEE_TOKEN bearer, path secret."""
    owner_code = oauth.ensure_owner_code()
    app = _app(public_url=ISSUER, token=TOKEN, path_secret=SECRET)
    with TestClient(app) as client:
        _, tokens = _full_flow(client, owner_code)
        oauth_header = {"Authorization": f"Bearer {tokens['access_token']}"}
        token_header = {"Authorization": f"Bearer {TOKEN}"}

        assert _initialize(client, "/mcp", oauth_header).status_code == 200
        assert _initialize(client, "/mcp", token_header).status_code == 200
        assert _initialize(client, f"/{SECRET}/mcp").status_code == 200
        assert _initialize(client, "/mcp").status_code == 401


# ── OAuth off: nothing changes ──


def test_oauth_off_serves_no_oauth_endpoints(clean_env):
    client = TestClient(_app(token=TOKEN))
    for path in (
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource/mcp",
        "/authorize",
        oauth.CONSENT_PATH,
    ):
        assert client.get(path).status_code == 404, path
    assert client.post("/register", json={"redirect_uris": [REDIRECT]}).status_code == 404


def test_oauth_off_leaves_the_401_body_as_it_was(clean_env):
    resp = TestClient(_app(token=TOKEN)).post("/mcp", json={})
    assert resp.status_code == 401
    assert resp.json()["error"] == "unauthorized"
    assert "resource_metadata" not in resp.headers["www-authenticate"]


def test_oauth_off_writes_no_state_file(clean_env):
    TestClient(_app(token=TOKEN)).post("/mcp", json={})
    assert not oauth.state_db_path().exists()
    assert not oauth.owner_code_path().exists()


# ── CLI surface ──


def test_serve_passes_public_url_through(clean_env, monkeypatch):
    from click.testing import CliRunner

    from memee.cli import cli

    calls = {}
    monkeypatch.setattr(sh, "serve_http", lambda **kw: calls.update(kw))
    result = CliRunner().invoke(
        cli, ["serve", "--transport", "http", "--public-url", ISSUER]
    )
    assert result.exit_code == 0, result.output
    assert calls["public_url"] == ISSUER


def test_serve_reports_a_bad_public_url_as_a_cli_error(clean_env, monkeypatch):
    from click.testing import CliRunner

    from memee.cli import cli

    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)
    result = CliRunner().invoke(
        cli, ["serve", "--transport", "http", "--public-url", "http://example.com"]
    )
    assert result.exit_code != 0
    assert "MEMEE_PUBLIC_URL" in result.output


def test_no_secrets_in_the_startup_banner(clean_env):
    line = sh.describe_startup(
        transport="http", host="127.0.0.1", port=7877,
        token=TOKEN, path_secret=SECRET, public_url=ISSUER,
    )
    assert TOKEN not in line and SECRET not in line
    assert json.dumps(line).count(ISSUER) == 1  # the issuer is public by design
