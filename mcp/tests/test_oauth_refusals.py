"""HTTP refusal contract tests for every ``RefusalReason`` rendered by ``oauth.py``."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

import oauth_state
import settings as settings_module
from main import app
from oauth_rules import RefusalReason
from oauth_state import hash_credential

SECRET = "test-secret-do-not-use-in-prod-needs-32-bytes-minimum"
BASE = "https://test.example.com"
CLIENT_ID = "client-1"
CLIENT_SECRET = "client-secret-1"
REDIRECT_URI = "https://app.example/cb"
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
BASIC_CHALLENGE = 'Basic realm="oauth"'


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module.settings, "mcp_base_url", BASE)
    monkeypatch.setattr(settings_module.settings, "secret_key", SECRET)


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


def _seed_client() -> None:
    oauth_state.registered_clients[CLIENT_ID] = {
        "client_id": CLIENT_ID,
        "client_secret": hash_credential(CLIENT_SECRET),
        "redirect_uris": [REDIRECT_URI],
        "client_name": "test",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "client_secret_post",
        "scope": "mcp",
    }


def _seed_auth_code(code: str = "code-1") -> None:
    oauth_state.auth_codes[code] = {
        "user_id": "11111111-2222-3333-4444-555555555555",
        "email": "user@example.com",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "redirect_uri": REDIRECT_URI,
        "scope": "mcp",
        "client_id": CLIENT_ID,
        "expires_at": datetime.now(UTC) + timedelta(minutes=10),
    }


REGISTER_REFUSALS: list[tuple[RefusalReason, dict[str, Any], int, dict[str, str]]] = [
    (
        RefusalReason.INVALID_REDIRECT_URI,
        {"redirect_uris": ["http://evil.example/cb"]},
        400,
        {
            "error": "invalid_redirect_uri",
            "error_description": (
                "redirect_uris must be a non-empty list of https:// or loopback http:// URIs"
            ),
        },
    ),
]


AUTHORIZE_REFUSALS: list[tuple[RefusalReason, dict[str, str], int, str]] = [
    (
        RefusalReason.UNSUPPORTED_RESPONSE_TYPE,
        {
            "response_type": "token",
            "code_challenge_method": "S256",
            "redirect_uri": REDIRECT_URI,
            "code_challenge": CHALLENGE,
            "client_id": CLIENT_ID,
        },
        400,
        "Only response_type=code is supported",
    ),
    (
        RefusalReason.UNSUPPORTED_CODE_CHALLENGE_METHOD,
        {
            "response_type": "code",
            "code_challenge_method": "plain",
            "redirect_uri": REDIRECT_URI,
            "code_challenge": CHALLENGE,
            "client_id": CLIENT_ID,
        },
        400,
        "Only code_challenge_method=S256 is supported",
    ),
    (
        RefusalReason.MISSING_REDIRECT_URI,
        {
            "response_type": "code",
            "code_challenge_method": "S256",
            "code_challenge": CHALLENGE,
            "client_id": CLIENT_ID,
        },
        400,
        "redirect_uri is required",
    ),
    (
        RefusalReason.MISSING_CODE_CHALLENGE,
        {
            "response_type": "code",
            "code_challenge_method": "S256",
            "redirect_uri": REDIRECT_URI,
            "client_id": CLIENT_ID,
        },
        400,
        "code_challenge is required (PKCE required)",
    ),
    (
        RefusalReason.UNKNOWN_AUTHORIZE_CLIENT,
        {
            "response_type": "code",
            "code_challenge_method": "S256",
            "redirect_uri": REDIRECT_URI,
            "code_challenge": CHALLENGE,
            "client_id": "unknown-client",
        },
        400,
        "Unknown client_id — register first via POST /oauth/register",
    ),
    (
        RefusalReason.UNREGISTERED_REDIRECT_URI,
        {
            "response_type": "code",
            "code_challenge_method": "S256",
            "redirect_uri": "https://other.example/cb",
            "code_challenge": CHALLENGE,
            "client_id": CLIENT_ID,
        },
        400,
        "redirect_uri not registered for this client",
    ),
]


TOKEN_REFUSALS: list[
    tuple[RefusalReason, bool, dict[str, str], dict[str, str], int, str, str | None]
] = [
    (
        RefusalReason.MALFORMED_BASIC_AUTH,
        True,
        {
            "grant_type": "authorization_code",
            "code": "code-1",
            "redirect_uri": REDIRECT_URI,
            "code_verifier": VERIFIER,
        },
        {"Authorization": "Basic !!!not-base64!!!"},
        401,
        "Malformed Basic authorization header",
        BASIC_CHALLENGE,
    ),
    (
        RefusalReason.UNKNOWN_CLIENT,
        False,
        {
            "grant_type": "authorization_code",
            "code": "code-1",
            "redirect_uri": REDIRECT_URI,
            "code_verifier": VERIFIER,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        },
        {},
        401,
        "Unknown client",
        BASIC_CHALLENGE,
    ),
    (
        RefusalReason.CLIENT_MISMATCH,
        True,
        {
            "grant_type": "authorization_code",
            "code": "code-1",
            "redirect_uri": REDIRECT_URI,
            "code_verifier": VERIFIER,
            "client_id": "other-client",
            "client_secret": CLIENT_SECRET,
        },
        {},
        400,
        "Grant was not issued to this client",
        None,
    ),
    (
        RefusalReason.CLIENT_AUTH_REQUIRED,
        True,
        {
            "grant_type": "authorization_code",
            "code": "code-1",
            "redirect_uri": REDIRECT_URI,
            "code_verifier": VERIFIER,
            "client_id": CLIENT_ID,
        },
        {},
        401,
        "Client authentication required",
        BASIC_CHALLENGE,
    ),
    (
        RefusalReason.CLIENT_AUTH_FAILED,
        True,
        {
            "grant_type": "authorization_code",
            "code": "code-1",
            "redirect_uri": REDIRECT_URI,
            "code_verifier": VERIFIER,
            "client_id": CLIENT_ID,
            "client_secret": "wrong-secret",
        },
        {},
        401,
        "Client authentication failed",
        BASIC_CHALLENGE,
    ),
    (
        RefusalReason.REDIRECT_URI_MISMATCH,
        True,
        {
            "grant_type": "authorization_code",
            "code": "code-1",
            "redirect_uri": "https://wrong.example/cb",
            "code_verifier": VERIFIER,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        },
        {},
        400,
        "redirect_uri mismatch",
        None,
    ),
    (
        RefusalReason.MISSING_CODE_VERIFIER,
        True,
        {
            "grant_type": "authorization_code",
            "code": "code-1",
            "redirect_uri": REDIRECT_URI,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        },
        {},
        400,
        "code_verifier is required",
        None,
    ),
    (
        RefusalReason.PKCE_VERIFICATION_FAILED,
        True,
        {
            "grant_type": "authorization_code",
            "code": "code-1",
            "redirect_uri": REDIRECT_URI,
            "code_verifier": "wrong-verifier",
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        },
        {},
        400,
        "PKCE verification failed",
        None,
    ),
]


def test_every_refusal_reason_has_a_route_contract_case() -> None:
    covered = (
        [case[0] for case in REGISTER_REFUSALS]
        + [case[0] for case in AUTHORIZE_REFUSALS]
        + [case[0] for case in TOKEN_REFUSALS]
    )
    assert len(covered) == len(RefusalReason)
    assert set(covered) == set(RefusalReason)


@pytest.mark.parametrize(
    ("reason", "body", "expected_status", "expected_json"),
    REGISTER_REFUSALS,
    ids=[case[0].value for case in REGISTER_REFUSALS],
)
async def test_register_refusal_http_contract(
    client: httpx.AsyncClient,
    reason: RefusalReason,
    body: dict[str, Any],
    expected_status: int,
    expected_json: dict[str, str],
) -> None:
    res = await client.post("/oauth/register", json=body)
    assert res.status_code == expected_status, reason
    assert res.json() == expected_json
    assert "www-authenticate" not in res.headers


@pytest.mark.parametrize(
    ("reason", "params", "expected_status", "expected_detail"),
    AUTHORIZE_REFUSALS,
    ids=[case[0].value for case in AUTHORIZE_REFUSALS],
)
async def test_authorize_refusal_http_contract(
    client: httpx.AsyncClient,
    reason: RefusalReason,
    params: dict[str, str],
    expected_status: int,
    expected_detail: str,
) -> None:
    _seed_client()
    res = await client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert res.status_code == expected_status, reason
    assert res.text == expected_detail
    assert "www-authenticate" not in res.headers


@pytest.mark.parametrize(
    (
        "reason",
        "register_client",
        "form",
        "headers",
        "expected_status",
        "expected_detail",
        "expected_www_authenticate",
    ),
    TOKEN_REFUSALS,
    ids=[case[0].value for case in TOKEN_REFUSALS],
)
async def test_token_refusal_http_contract(
    client: httpx.AsyncClient,
    reason: RefusalReason,
    register_client: bool,
    form: dict[str, str],
    headers: dict[str, str],
    expected_status: int,
    expected_detail: str,
    expected_www_authenticate: str | None,
) -> None:
    if register_client:
        _seed_client()
    _seed_auth_code()
    res = await client.post("/oauth/token", data=form, headers=headers)
    assert res.status_code == expected_status, reason
    assert res.text == expected_detail
    assert res.headers.get("www-authenticate") == expected_www_authenticate
