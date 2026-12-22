"""Authorize → Token end-to-end tests (PKCE + refresh-token rotation)."""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest

import oauth
import oauth_state
import settings as settings_module
from main import app
from oauth_state import hash_credential
from services.oauth_store import (
    StoreUnavailableError,
    load_refresh_tokens,
    load_registered_clients,
)

SECRET = "test-secret-do-not-use-in-prod-needs-32-bytes-minimum"
SUPABASE_URL = "https://supabase.test"
BASE = "https://test.example.com"
USER_ID = "11111111-2222-3333-4444-555555555555"


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module.settings, "mcp_base_url", BASE)
    monkeypatch.setattr(settings_module.settings, "secret_key", SECRET)
    monkeypatch.setattr(settings_module.settings, "supabase_url", SUPABASE_URL)


@pytest.fixture(autouse=True)
def _clear_state() -> None:
    oauth_state.registered_clients.clear()
    oauth_state.oauth_sessions.clear()
    oauth_state.auth_codes.clear()
    oauth_state.refresh_tokens.clear()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


async def _register(client: httpx.AsyncClient, redirect: str = "https://app/cb") -> str:
    res = await client.post(
        "/oauth/register",
        json={"client_name": "test", "redirect_uris": [redirect]},
    )
    assert res.status_code == 201
    return str(res.json()["client_id"])


# ---------------------------------------------------------------------------
# /oauth/authorize
# ---------------------------------------------------------------------------


async def test_authorize_redirects_to_web_app_relay(client: httpx.AsyncClient) -> None:
    cid = await _register(client)
    _verifier, challenge = _pkce_pair()
    res = await client.get(
        "/oauth/authorize",
        params={
            "client_id": cid,
            "redirect_uri": "https://app/cb",
            "state": "client-state-123",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "response_type": "code",
            "scope": "mcp",
        },
        follow_redirects=False,
    )
    assert res.status_code == 302
    loc = res.headers["location"]
    assert loc.startswith("https://kindred.interstellarai.net/mcp-auth?flow=")
    flow_key = parse_qs(urlparse(loc).query)["flow"][0]
    assert flow_key in oauth_state.oauth_sessions
    assert oauth_state.oauth_sessions[flow_key]["client_state"] == "client-state-123"
    assert oauth_state.oauth_sessions[flow_key]["redirect_uri"] == "https://app/cb"


async def test_flow_keys_stay_out_of_the_logs(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    oauth_state.oauth_sessions["in-flight-key-of-another-user"] = {
        "expires_at": datetime.now(UTC) + timedelta(minutes=5)
    }
    cid = await _register(client)
    _v, challenge = _pkce_pair()
    with caplog.at_level(logging.DEBUG):
        res = await client.get(
            "/oauth/authorize",
            params={
                "client_id": cid,
                "redirect_uri": "https://app/cb",
                "code_challenge": challenge,
            },
            follow_redirects=False,
        )
        flow_key = parse_qs(urlparse(res.headers["location"]).query)["flow"][0]
        with patch("oauth._verify_supabase_token", return_value={"id": USER_ID}):
            done = await client.post(
                "/oauth/code-from-session",
                json={"flow_id": flow_key, "access_token": "supabase-token"},
            )
    assert done.status_code == 200
    assert cid in caplog.text
    assert flow_key[:8] not in caplog.text
    assert "in-fligh" not in caplog.text


async def test_authorize_rejects_unknown_redirect_uri(client: httpx.AsyncClient) -> None:
    cid = await _register(client, redirect="https://app/cb")
    _v, challenge = _pkce_pair()
    res = await client.get(
        "/oauth/authorize",
        params={
            "client_id": cid,
            "redirect_uri": "https://evil.com/cb",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert res.status_code == 400


@pytest.mark.parametrize(
    ("stored", "requested", "status"),
    [
        (["http://localhost:33418/cb"], "http://localhost:33418/cb", 302),
        (["http://localhost:33418/cb"], "http://localhost:3341", 400),
        # Rows persisted before #156 hold the list as an encoded string.
        ('["http://localhost:33418/cb"]', "http://localhost:33418/cb", 302),
        ('["http://localhost:33418/cb"]', "http://localhost:3341", 400),
        # Registrations before #146 could store a bare string.
        ('"http://localhost:33418/cb"', "http://localhost:3341", 400),
    ],
)
async def test_authorize_matches_reloaded_redirect_uri_exactly(
    client: httpx.AsyncClient, stored: object, requested: str, status: int
) -> None:
    with patch("services.oauth_store._client") as db:
        db().rpc().execute.return_value = MagicMock(
            data=[{"client_id": "c1", "client_secret": "s", "redirect_uris": stored}]
        )
        oauth_state.registered_clients.update(load_registered_clients())
    _v, challenge = _pkce_pair()
    res = await client.get(
        "/oauth/authorize",
        params={"client_id": "c1", "redirect_uri": requested, "code_challenge": challenge},
        follow_redirects=False,
    )
    assert res.status_code == status


async def test_authorize_rejects_missing_code_challenge(client: httpx.AsyncClient) -> None:
    cid = await _register(client)
    res = await client.get(
        "/oauth/authorize",
        params={
            "client_id": cid,
            "redirect_uri": "https://app/cb",
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert res.status_code == 400


async def test_authorize_rejects_plain_pkce(client: httpx.AsyncClient) -> None:
    cid = await _register(client)
    _v, challenge = _pkce_pair()
    res = await client.get(
        "/oauth/authorize",
        params={
            "client_id": cid,
            "redirect_uri": "https://app/cb",
            "code_challenge": challenge,
            "code_challenge_method": "plain",
        },
        follow_redirects=False,
    )
    assert res.status_code == 400


async def test_authorize_rejects_unknown_client_id(client: httpx.AsyncClient) -> None:
    _v, challenge = _pkce_pair()
    res = await client.get(
        "/oauth/authorize",
        params={
            "client_id": "does-not-exist",
            "redirect_uri": "https://app/cb",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert res.status_code == 400


# ---------------------------------------------------------------------------
# /oauth/token (authorization_code)
# ---------------------------------------------------------------------------


PUBLIC_CLIENT_ID = "test-client"
CONF_CLIENT_ID = "conf-client"
CONF_SECRET = "conf-secret-value"


def _seed_client(client_id: str, method: str, secret: str = "unused-secret") -> None:
    oauth_state.registered_clients[client_id] = {
        "client_id": client_id,
        "client_secret": hash_credential(secret),
        "redirect_uris": ["https://app/cb"],
        "client_name": client_id,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
        "scope": "mcp",
    }


@pytest.fixture(autouse=True)
def _seed_public_client(_clear_state: None) -> None:
    _seed_client(PUBLIC_CLIENT_ID, "none")


def _seed_auth_code(
    *, code: str, verifier: str, redirect_uri: str, client_id: str = PUBLIC_CLIENT_ID
) -> None:
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    oauth_state.auth_codes[code] = {
        "user_id": USER_ID,
        "email": "u@example.com",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "redirect_uri": redirect_uri,
        "scope": "mcp",
        "client_id": client_id,
        "expires_at": datetime.now(UTC) + timedelta(minutes=5),
    }


async def test_token_authorization_code_returns_jwt(client: httpx.AsyncClient) -> None:
    verifier, _ = _pkce_pair()
    _seed_auth_code(code="ac-1", verifier=verifier, redirect_uri="https://app/cb")
    res = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": "ac-1",
            "redirect_uri": "https://app/cb",
            "code_verifier": verifier,
            "client_id": "test-client",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["token_type"] == "bearer"
    assert "access_token" in body and "refresh_token" in body
    claims = jwt.decode(body["access_token"], SECRET, algorithms=["HS256"])
    assert claims["sub"] == USER_ID
    assert claims["email"] == "u@example.com"


async def test_token_rejects_wrong_verifier(client: httpx.AsyncClient) -> None:
    verifier, _ = _pkce_pair()
    _seed_auth_code(code="ac-2", verifier=verifier, redirect_uri="https://app/cb")
    res = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": "ac-2",
            "redirect_uri": "https://app/cb",
            "code_verifier": "the-wrong-verifier",
        },
    )
    assert res.status_code == 400


async def test_token_rejects_redirect_uri_mismatch(client: httpx.AsyncClient) -> None:
    verifier, _ = _pkce_pair()
    _seed_auth_code(code="ac-3", verifier=verifier, redirect_uri="https://app/cb")
    res = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": "ac-3",
            "redirect_uri": "https://wrong.example/cb",
            "code_verifier": verifier,
        },
    )
    assert res.status_code == 400


async def test_token_auth_code_is_single_use(client: httpx.AsyncClient) -> None:
    verifier, _ = _pkce_pair()
    _seed_auth_code(code="ac-4", verifier=verifier, redirect_uri="https://app/cb")
    data = {
        "grant_type": "authorization_code",
        "code": "ac-4",
        "redirect_uri": "https://app/cb",
        "code_verifier": verifier,
    }
    r1 = await client.post("/oauth/token", data=data)
    r2 = await client.post("/oauth/token", data=data)
    assert r1.status_code == 200
    assert r2.status_code == 400


# ---------------------------------------------------------------------------
# /oauth/token (authorization_code) — client authentication
# ---------------------------------------------------------------------------


def _auth_code_form(code: str, verifier: str, **extra: str) -> dict[str, str]:
    return {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "https://app/cb",
        "code_verifier": verifier,
        **extra,
    }


async def test_auth_code_rejects_other_client_id(client: httpx.AsyncClient) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_post", CONF_SECRET)
    verifier, _ = _pkce_pair()
    _seed_auth_code(code="ac-x1", verifier=verifier, redirect_uri="https://app/cb")
    res = await client.post(
        "/oauth/token",
        data=_auth_code_form(
            "ac-x1", verifier, client_id=CONF_CLIENT_ID, client_secret=CONF_SECRET
        ),
    )
    assert res.status_code == 400
    assert not oauth_state.refresh_tokens
    # A failed authentication must not consume the code.
    assert "ac-x1" in oauth_state.auth_codes


async def test_auth_code_confidential_client_requires_secret(client: httpx.AsyncClient) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_post", CONF_SECRET)
    verifier, _ = _pkce_pair()
    _seed_auth_code(
        code="ac-x2", verifier=verifier, redirect_uri="https://app/cb", client_id=CONF_CLIENT_ID
    )
    res = await client.post(
        "/oauth/token", data=_auth_code_form("ac-x2", verifier, client_id=CONF_CLIENT_ID)
    )
    assert res.status_code == 401
    assert "ac-x2" in oauth_state.auth_codes


async def test_auth_code_confidential_client_rejects_wrong_secret(
    client: httpx.AsyncClient,
) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_post", CONF_SECRET)
    verifier, _ = _pkce_pair()
    _seed_auth_code(
        code="ac-x3", verifier=verifier, redirect_uri="https://app/cb", client_id=CONF_CLIENT_ID
    )
    res = await client.post(
        "/oauth/token",
        data=_auth_code_form("ac-x3", verifier, client_id=CONF_CLIENT_ID, client_secret="wrong"),
    )
    assert res.status_code == 401


async def test_auth_code_confidential_client_basic_auth_binds_refresh_token(
    client: httpx.AsyncClient,
) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_basic", CONF_SECRET)
    verifier, _ = _pkce_pair()
    _seed_auth_code(
        code="ac-x4", verifier=verifier, redirect_uri="https://app/cb", client_id=CONF_CLIENT_ID
    )
    basic = base64.b64encode(f"{CONF_CLIENT_ID}:{CONF_SECRET}".encode()).decode()
    res = await client.post(
        "/oauth/token",
        # Basic credentials take precedence; a form client_id must not rebind the token.
        data=_auth_code_form("ac-x4", verifier, client_id=PUBLIC_CLIENT_ID),
        headers={"Authorization": f"Basic {basic}"},
    )
    assert res.status_code == 200
    rt = res.json()["refresh_token"]
    assert oauth_state.refresh_tokens[hash_credential(rt)]["client_id"] == CONF_CLIENT_ID


async def test_auth_code_rejects_unregistered_client(client: httpx.AsyncClient) -> None:
    verifier, _ = _pkce_pair()
    _seed_auth_code(code="ac-x5", verifier=verifier, redirect_uri="https://app/cb")
    oauth_state.registered_clients.pop(PUBLIC_CLIENT_ID)
    res = await client.post("/oauth/token", data=_auth_code_form("ac-x5", verifier))
    assert res.status_code == 401


# ---------------------------------------------------------------------------
# /oauth/token (refresh_token)
# ---------------------------------------------------------------------------


async def test_refresh_token_rotation(client: httpx.AsyncClient) -> None:
    verifier, _ = _pkce_pair()
    _seed_auth_code(code="ac-5", verifier=verifier, redirect_uri="https://app/cb")
    r1 = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": "ac-5",
            "redirect_uri": "https://app/cb",
            "code_verifier": verifier,
        },
    )
    refresh_1 = r1.json()["refresh_token"]

    r2 = await client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh_1},
    )
    assert r2.status_code == 200
    body = r2.json()
    refresh_2 = body["refresh_token"]
    assert refresh_2 != refresh_1
    claims = jwt.decode(body["access_token"], SECRET, algorithms=["HS256"])
    assert claims["sub"] == USER_ID

    # Old refresh token must now be rejected (single-use rotation).
    r3 = await client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh_1},
    )
    assert r3.status_code == 400


async def test_token_rotation_persists_raw_tokens(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database hashes what it is sent, so the store must get the raw tokens."""
    saved: list[str] = []
    deleted: list[str] = []
    monkeypatch.setattr(oauth, "save_refresh_token", lambda t, _e: saved.append(t))
    monkeypatch.setattr(oauth, "delete_refresh_token", lambda t: deleted.append(t) or True)

    verifier, _ = _pkce_pair()
    _seed_auth_code(code="ac-del", verifier=verifier, redirect_uri="https://app/cb")
    r1 = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": "ac-del",
            "redirect_uri": "https://app/cb",
            "code_verifier": verifier,
        },
    )
    assert r1.status_code == 200
    refresh_token_1 = r1.json()["refresh_token"]

    r2 = await client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh_token_1},
    )
    assert r2.status_code == 200
    assert saved == [refresh_token_1, r2.json()["refresh_token"]]
    assert deleted == [refresh_token_1]


async def test_refresh_refused_when_grant_revoked_in_db(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh token whose DB row is gone (account deleted) mints nothing."""
    monkeypatch.setattr(oauth, "delete_refresh_token", lambda _t: False)

    verifier, _ = _pkce_pair()
    _seed_auth_code(code="ac-revoked", verifier=verifier, redirect_uri="https://app/cb")
    r1 = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": "ac-revoked",
            "redirect_uri": "https://app/cb",
            "code_verifier": verifier,
        },
    )
    assert r1.status_code == 200
    refresh_token_1 = r1.json()["refresh_token"]

    r2 = await client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh_token_1},
    )
    assert r2.status_code == 400
    assert "access_token" not in r2.text
    assert hash_credential(refresh_token_1) not in oauth_state.refresh_tokens


# ---------------------------------------------------------------------------
# /oauth/token (refresh_token) — client authentication
# ---------------------------------------------------------------------------


async def _issue_refresh(client: httpx.AsyncClient, code: str, client_id: str) -> str:
    verifier, _ = _pkce_pair()
    _seed_auth_code(
        code=code, verifier=verifier, redirect_uri="https://app/cb", client_id=client_id
    )
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "https://app/cb",
        "code_verifier": verifier,
        "client_id": client_id,
    }
    if client_id == CONF_CLIENT_ID:
        data["client_secret"] = CONF_SECRET
    res = await client.post("/oauth/token", data=data)
    assert res.status_code == 200
    return str(res.json()["refresh_token"])


async def test_refresh_confidential_client_requires_secret(client: httpx.AsyncClient) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_post", CONF_SECRET)
    rt = await _issue_refresh(client, "ac-c1", CONF_CLIENT_ID)
    res = await client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": rt, "client_id": CONF_CLIENT_ID},
    )
    assert res.status_code == 401
    # A failed authentication must not consume the refresh token.
    assert hash_credential(rt) in oauth_state.refresh_tokens


async def test_refresh_confidential_client_rejects_wrong_secret(
    client: httpx.AsyncClient,
) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_post", CONF_SECRET)
    rt = await _issue_refresh(client, "ac-c2", CONF_CLIENT_ID)
    res = await client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": rt,
            "client_id": CONF_CLIENT_ID,
            "client_secret": "wrong",
        },
    )
    assert res.status_code == 401
    assert hash_credential(rt) in oauth_state.refresh_tokens


async def test_refresh_confidential_client_rejects_missing_credentials(
    client: httpx.AsyncClient,
) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_post", CONF_SECRET)
    rt = await _issue_refresh(client, "ac-c3", CONF_CLIENT_ID)
    res = await client.post(
        "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": rt}
    )
    assert res.status_code == 401


async def test_refresh_confidential_client_post_secret_succeeds(
    client: httpx.AsyncClient,
) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_post", CONF_SECRET)
    rt = await _issue_refresh(client, "ac-c4", CONF_CLIENT_ID)
    res = await client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": rt,
            "client_id": CONF_CLIENT_ID,
            "client_secret": CONF_SECRET,
        },
    )
    assert res.status_code == 200
    assert hash_credential(rt) not in oauth_state.refresh_tokens


async def test_refresh_confidential_client_basic_auth_succeeds(
    client: httpx.AsyncClient,
) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_basic", CONF_SECRET)
    rt = await _issue_refresh(client, "ac-c5", CONF_CLIENT_ID)
    basic = base64.b64encode(f"{CONF_CLIENT_ID}:{CONF_SECRET}".encode()).decode()
    res = await client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": rt},
        headers={"Authorization": f"Basic {basic}"},
    )
    assert res.status_code == 200


async def test_refresh_rejects_other_clients_token(client: httpx.AsyncClient) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_post", CONF_SECRET)
    rt = await _issue_refresh(client, "ac-c6", PUBLIC_CLIENT_ID)
    res = await client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": rt,
            "client_id": CONF_CLIENT_ID,
            "client_secret": CONF_SECRET,
        },
    )
    assert res.status_code == 400
    assert hash_credential(rt) in oauth_state.refresh_tokens


async def test_refresh_public_client_with_matching_client_id(client: httpx.AsyncClient) -> None:
    rt = await _issue_refresh(client, "ac-p1", PUBLIC_CLIENT_ID)
    res = await client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": rt, "client_id": PUBLIC_CLIENT_ID},
    )
    assert res.status_code == 200


async def test_refresh_rejects_unregistered_client(client: httpx.AsyncClient) -> None:
    rt = await _issue_refresh(client, "ac-p2", PUBLIC_CLIENT_ID)
    oauth_state.registered_clients.pop(PUBLIC_CLIENT_ID)
    res = await client.post(
        "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": rt}
    )
    assert res.status_code == 401


# ---------------------------------------------------------------------------
# Stored credentials are hashes (SEC-016)
# ---------------------------------------------------------------------------

RAW_REFRESH = "refresh-token-value"


def _reload_from_db(stored_refresh: str, stored_secret: str) -> None:
    """Hydrate state from DB rows, as a server restart does."""
    token_row = {
        "token": stored_refresh,
        "user_id": USER_ID,
        "email": None,
        "client_id": CONF_CLIENT_ID,
        "scope": "mcp",
        "expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
    }
    client_row = {
        "client_id": CONF_CLIENT_ID,
        "client_secret": stored_secret,
        "redirect_uris": ["https://app/cb"],
        "token_endpoint_auth_method": "client_secret_post",
    }
    with patch("services.oauth_store._client") as db:
        db().rpc().execute.return_value = MagicMock(data=[token_row])
        oauth_state.refresh_tokens.update(load_refresh_tokens())
        db().rpc().execute.return_value = MagicMock(data=[client_row])
        oauth_state.registered_clients.update(load_registered_clients())


async def _refresh(client: httpx.AsyncClient, token: str, secret: str) -> httpx.Response:
    return await client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": token,
            "client_id": CONF_CLIENT_ID,
            "client_secret": secret,
        },
    )


async def test_unconverted_rows_keep_working_after_restart(client: httpx.AsyncClient) -> None:
    """A server can start before migration 010 has hashed the rows."""
    _reload_from_db(RAW_REFRESH, CONF_SECRET)
    res = await _refresh(client, RAW_REFRESH, CONF_SECRET)
    assert res.status_code == 200


async def test_stored_values_are_not_credentials(client: httpx.AsyncClient) -> None:
    stored_refresh = hashlib.sha256(RAW_REFRESH.encode()).hexdigest()
    stored_secret = hashlib.sha256(CONF_SECRET.encode()).hexdigest()
    _reload_from_db(stored_refresh, stored_secret)

    assert (await _refresh(client, stored_refresh, CONF_SECRET)).status_code == 400
    assert (await _refresh(client, RAW_REFRESH, stored_secret)).status_code == 401
    # Neither attempt consumed the token.
    assert (await _refresh(client, RAW_REFRESH, CONF_SECRET)).status_code == 200


# ---------------------------------------------------------------------------
# Reuse of rotated refresh tokens (SEC-019)
# ---------------------------------------------------------------------------


async def _refresh_public(client: httpx.AsyncClient, token: str) -> httpx.Response:
    return await client.post(
        "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": token}
    )


async def test_reuse_revokes_only_that_login(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    deleted: list[str] = []
    monkeypatch.setattr(oauth, "delete_refresh_token", lambda t: deleted.append(t) or True)
    other_login = await _issue_refresh(client, "ac-r1", PUBLIC_CLIENT_ID)
    first = current = await _issue_refresh(client, "ac-r2", PUBLIC_CLIENT_ID)
    for _ in range(3):
        current = (await _refresh_public(client, current)).json()["refresh_token"]

    assert (await _refresh_public(client, first)).status_code == 400

    assert deleted[-1] == current
    assert (await _refresh_public(client, current)).status_code == 400
    assert (await _refresh_public(client, other_login)).status_code == 200


async def test_reuse_is_detected_after_restart(client: httpx.AsyncClient) -> None:
    _reload_from_db(hash_credential(RAW_REFRESH), hash_credential(CONF_SECRET))
    current = (await _refresh(client, RAW_REFRESH, CONF_SECRET)).json()["refresh_token"]
    oauth_state.refresh_tokens.clear()
    _reload_from_db(hash_credential(current), hash_credential(CONF_SECRET))

    assert (await _refresh(client, RAW_REFRESH, CONF_SECRET)).status_code == 400
    assert (await _refresh(client, current, CONF_SECRET)).status_code == 400


async def test_reuse_revokes_only_for_an_authenticated_client(client: httpx.AsyncClient) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_post", CONF_SECRET)
    first = await _issue_refresh(client, "ac-r3", CONF_CLIENT_ID)
    current = (await _refresh(client, first, CONF_SECRET)).json()["refresh_token"]

    assert (await _refresh_public(client, first)).status_code == 401
    assert hash_credential(current) in oauth_state.refresh_tokens

    assert (await _refresh(client, first, CONF_SECRET)).status_code == 400
    assert hash_credential(current) not in oauth_state.refresh_tokens


async def test_refresh_the_database_cannot_record_issues_nothing(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = await _issue_refresh(client, "ac-r4", PUBLIC_CLIENT_ID)
    with monkeypatch.context() as outage:
        outage.setattr(oauth, "delete_refresh_token", MagicMock(side_effect=StoreUnavailableError))
        res = await _refresh_public(client, token)
    assert res.status_code == 503
    assert "access_token" not in res.text
    assert list(oauth_state.refresh_tokens) == [hash_credential(token)]

    assert (await _refresh_public(client, token)).status_code == 200


async def test_rotation_is_capped_so_reuse_cannot_be_outrun(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oauth, "MAX_REFRESH_ROTATIONS", 3)
    first = current = await _issue_refresh(client, "ac-r5", PUBLIC_CLIENT_ID)
    for _ in range(3):
        current = (await _refresh_public(client, current)).json()["refresh_token"]

    # Refused at the limit, and kept so that reuse can still be traced to it.
    assert (await _refresh_public(client, current)).status_code == 400
    assert hash_credential(current) in oauth_state.refresh_tokens

    assert (await _refresh_public(client, first)).status_code == 400
    assert hash_credential(current) not in oauth_state.refresh_tokens


async def test_capped_token_still_requires_client_authentication(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oauth, "MAX_REFRESH_ROTATIONS", 1)
    _seed_client(CONF_CLIENT_ID, "client_secret_post", CONF_SECRET)
    first = await _issue_refresh(client, "ac-r6", CONF_CLIENT_ID)
    current = (await _refresh(client, first, CONF_SECRET)).json()["refresh_token"]

    assert (await _refresh_public(client, current)).status_code == 401
    assert (await _refresh(client, current, CONF_SECRET)).status_code == 400


async def test_reuse_revokes_when_the_database_delete_fails(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await _issue_refresh(client, "ac-r7", PUBLIC_CLIENT_ID)
    current = (await _refresh_public(client, first)).json()["refresh_token"]

    with monkeypatch.context() as outage:
        outage.setattr(oauth, "delete_refresh_token", MagicMock(side_effect=StoreUnavailableError))
        assert (await _refresh_public(client, first)).status_code == 400

    assert (await _refresh_public(client, current)).status_code == 400


def test_successor_depends_on_the_secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Otherwise the holder of one old token could compute the live one."""
    successor = oauth._next_refresh_token(RAW_REFRESH)
    monkeypatch.setattr(oauth.settings, "secret_key", SECRET + "-other")
    assert oauth._next_refresh_token(RAW_REFRESH) != successor
