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
from auth import resolve_user_id_from_jwt
from main import app, build_app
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


@pytest.mark.parametrize("unset", ["secret_key", "mcp_base_url"])
async def test_authorize_without_jwt_config_starts_no_flow(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, unset: str
) -> None:
    cid = await _register(client)
    monkeypatch.setattr(settings_module.settings, unset, "")
    _v, challenge = _pkce_pair()
    res = await client.get(
        "/oauth/authorize",
        params={
            "client_id": cid,
            "redirect_uri": "https://app/cb",
            "code_challenge": challenge,
        },
        follow_redirects=False,
    )
    assert res.status_code == 501
    assert not oauth_state.oauth_sessions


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
    claims = jwt.decode(
        body["access_token"], SECRET, algorithms=["HS256"], audience="mcp", issuer=BASE
    )
    assert claims["sub"] == USER_ID
    assert "email" not in claims


async def test_issued_token_authenticates(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issuing and validation must agree on the issuer, trailing slash or not."""
    monkeypatch.setattr(settings_module.settings, "mcp_base_url", BASE + "/")
    verifier, _ = _pkce_pair()
    _seed_auth_code(code="ac-rt", verifier=verifier, redirect_uri="https://app/cb")
    res = await client.post("/oauth/token", data=_auth_code_form("ac-rt", verifier))
    assert resolve_user_id_from_jwt(res.json()["access_token"]) == USER_ID


@pytest.mark.parametrize("unset", ["secret_key", "mcp_base_url"])
async def test_token_without_jwt_config_keeps_the_code(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, unset: str
) -> None:
    monkeypatch.setattr(settings_module.settings, unset, "")
    verifier, _ = _pkce_pair()
    _seed_auth_code(code="ac-nb", verifier=verifier, redirect_uri="https://app/cb")
    res = await client.post("/oauth/token", data=_auth_code_form("ac-nb", verifier))
    assert res.status_code == 501
    assert "ac-nb" in oauth_state.auth_codes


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
    claims = jwt.decode(
        body["access_token"], SECRET, algorithms=["HS256"], audience="mcp", issuer=BASE
    )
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
# What the version before token families (#185) rotated RAW_REFRESH to under SECRET.
LEGACY_1 = "1.62Ab85D3KjBn_HFReVWXN4raNEHgnVHrVinIWVer6Rs"
LEGACY_2 = "2.myvxX4mh4jGdgwtfgV-M8S-Qj04muF8gcddPr1kfB7w"


def _reload_from_db(stored_refresh: str, stored_secret: str, family_id: str | None = None) -> None:
    """Hydrate state from DB rows, as a server restart does."""
    token_row = {
        "token": stored_refresh,
        "family_id": family_id,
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


async def test_hydrated_session_with_expired_access_token_gets_new_jwt() -> None:
    now = datetime.now(UTC)
    token_row = {
        "token": hash_credential(RAW_REFRESH),
        "family_id": None,
        "user_id": USER_ID,
        "email": None,
        "client_id": CONF_CLIENT_ID,
        "scope": "mcp",
        "expires_at": (now + timedelta(days=1)).isoformat(),
        "access_token_issued_at": (
            now - timedelta(seconds=oauth.JWT_EXPIRY_SECONDS + 3600)
        ).isoformat(),
    }
    client_row = {
        "client_id": CONF_CLIENT_ID,
        "client_secret": hash_credential(CONF_SECRET),
        "redirect_uris": ["https://app/cb"],
        "token_endpoint_auth_method": "client_secret_post",
        "created_at": now.isoformat(),
    }

    def rpc(name: str, _params: dict[str, object]) -> MagicMock:
        rows = [token_row] if name == "load_oauth_refresh_tokens" else [client_row]
        call = MagicMock()
        call.execute.return_value = MagicMock(data=rows)
        return call

    with patch("services.oauth_store._client") as db:
        db().rpc.side_effect = rpc
        hydrated_app = build_app()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=hydrated_app), base_url="http://test"
    ) as c:
        res = await _refresh(c, RAW_REFRESH, CONF_SECRET)

    assert res.status_code == 200
    body = res.json()
    claims = jwt.decode(
        body["access_token"], SECRET, algorithms=["HS256"], audience="mcp", issuer=BASE
    )
    assert claims["sub"] == USER_ID
    assert claims["exp"] > int(now.timestamp())
    assert body["refresh_token"] != RAW_REFRESH


async def test_expired_refresh_token_in_memory_is_refused(client: httpx.AsyncClient) -> None:
    _seed_client(CONF_CLIENT_ID, "client_secret_post", CONF_SECRET)
    oauth_state.refresh_tokens[hash_credential(RAW_REFRESH)] = {
        "user_id": USER_ID,
        "email": None,
        "client_id": CONF_CLIENT_ID,
        "scope": "mcp",
        "expires_at": datetime.now(UTC) - timedelta(hours=1),
        "access_token_issued_at": datetime.now(UTC) - timedelta(days=10),
        "family_id": hash_credential(RAW_REFRESH),
    }

    res = await _refresh(client, RAW_REFRESH, CONF_SECRET)

    assert res.status_code == 400
    assert "access_token" not in res.text
    assert hash_credential(RAW_REFRESH) not in oauth_state.refresh_tokens


# ---------------------------------------------------------------------------
# Reuse of rotated refresh tokens (SEC-019)
# ---------------------------------------------------------------------------


async def _refresh_public(client: httpx.AsyncClient, token: str) -> httpx.Response:
    return await client.post(
        "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": token}
    )


@pytest.mark.parametrize("reused", [0, 2])
async def test_reuse_revokes_only_that_login(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, reused: int
) -> None:
    revoked: list[tuple[str, str]] = []
    monkeypatch.setattr(oauth, "revoke_refresh_token_family", lambda *ids: revoked.append(ids))
    other_login = await _issue_refresh(client, "ac-r1", PUBLIC_CLIENT_ID)
    tokens = [await _issue_refresh(client, "ac-r2", PUBLIC_CLIENT_ID)]
    for _ in range(3):
        tokens.append((await _refresh_public(client, tokens[-1])).json()["refresh_token"])
    current = tokens[-1]

    assert (await _refresh_public(client, tokens[reused])).status_code == 400

    assert revoked == [(hash_credential(tokens[0]), hash_credential(current))]
    assert (await _refresh_public(client, current)).status_code == 400
    assert (await _refresh_public(client, other_login)).status_code == 200


async def test_reuse_is_detected_after_restart_with_a_new_secret_key(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reload_from_db(hash_credential(RAW_REFRESH), hash_credential(CONF_SECRET))
    current = (await _refresh(client, RAW_REFRESH, CONF_SECRET)).json()["refresh_token"]
    oauth_state.refresh_tokens.clear()
    _reload_from_db(
        hash_credential(current), hash_credential(CONF_SECRET), hash_credential(RAW_REFRESH)
    )
    monkeypatch.setattr(oauth.settings, "secret_key", SECRET + "-other")

    assert (await _refresh(client, RAW_REFRESH, CONF_SECRET)).status_code == 400
    assert (await _refresh(client, current, CONF_SECRET)).status_code == 400


@pytest.mark.parametrize("reused", [RAW_REFRESH, LEGACY_1, LEGACY_2])
async def test_reuse_of_a_token_from_before_families_is_detected(
    client: httpx.AsyncClient, reused: str
) -> None:
    _reload_from_db(hash_credential(LEGACY_2), hash_credential(CONF_SECRET))
    current = (await _refresh(client, LEGACY_2, CONF_SECRET)).json()["refresh_token"]

    assert (await _refresh(client, reused, CONF_SECRET)).status_code == 400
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


async def test_reuse_revokes_when_the_database_delete_fails(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await _issue_refresh(client, "ac-r7", PUBLIC_CLIENT_ID)
    current = (await _refresh_public(client, first)).json()["refresh_token"]

    with monkeypatch.context() as outage:
        outage.setattr(
            oauth, "revoke_refresh_token_family", MagicMock(side_effect=StoreUnavailableError)
        )
        assert (await _refresh_public(client, first)).status_code == 400

    assert (await _refresh_public(client, current)).status_code == 400
