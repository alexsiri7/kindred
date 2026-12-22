"""JWKS/ES256 token verification: valid, invalid, missing bearer."""

from __future__ import annotations

import io
import json
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from jwt.algorithms import ECAlgorithm

from auth import get_current_user

USER_ID = "11111111-2222-3333-4444-555555555555"

# Generate a throwaway EC P-256 key pair for tests.
_PRIVATE_KEY = ec.generate_private_key(ec.SECP256R1())
_PUBLIC_KEY = _PRIVATE_KEY.public_key()


def _make_token(
    sub: str = USER_ID,
    email: str = "u@example.com",
    user_metadata: dict | None = None,
    private_key=_PRIVATE_KEY,
    aud: str = "authenticated",
    exp_delta: timedelta = timedelta(minutes=5),
    kid: str | None = None,
) -> str:
    now = datetime.now(UTC)
    claims = {
        "sub": sub,
        "email": email,
        "aud": aud,
        "iat": int(now.timestamp()),
        "exp": int((now + exp_delta).timestamp()),
    }
    if user_metadata is not None:
        claims["user_metadata"] = user_metadata
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid} if kid else None)


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _make_mock_jwks_client(public_key=_PUBLIC_KEY) -> MagicMock:
    """Return a mock PyJWKClient whose get_signing_key_from_jwt yields public_key.

    jwt.decode() accepts a raw EC public key object directly (the non-PyJWK path
    in api_jws._verify_signature), so we return the key itself — no wrapper needed.
    """
    mock_client = MagicMock()
    mock_client.get_signing_key_from_jwt.return_value = public_key
    return mock_client


@pytest.mark.asyncio
async def test_valid_token_returns_user() -> None:
    token = _make_token()
    with patch("auth._get_jwks_client", return_value=_make_mock_jwks_client()):
        user = await get_current_user(_bearer(token))
    assert user["user_id"] == USER_ID
    assert user["email"] == "u@example.com"
    assert user["jwt"] == token


@pytest.mark.asyncio
async def test_get_current_user_returns_user_metadata() -> None:
    metadata = {"timezone": "Europe/London", "transcript_enabled": False}
    token = _make_token(user_metadata=metadata)
    with patch("auth._get_jwks_client", return_value=_make_mock_jwks_client()):
        user = await get_current_user(_bearer(token))
    assert user["user_metadata"] == metadata


@pytest.mark.asyncio
async def test_get_current_user_user_metadata_defaults_to_empty_dict() -> None:
    token = _make_token()
    with patch("auth._get_jwks_client", return_value=_make_mock_jwks_client()):
        user = await get_current_user(_bearer(token))
    assert user["user_metadata"] == {}


@pytest.mark.asyncio
async def test_invalid_token_rejected() -> None:
    # Token signed with a different private key — wrong key, verification fails.
    other_private_key = ec.generate_private_key(ec.SECP256R1())
    token = _make_token(private_key=other_private_key)
    with patch("auth._get_jwks_client", return_value=_make_mock_jwks_client()):
        with pytest.raises(HTTPException) as exc:
            await get_current_user(_bearer(token))
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_missing_bearer_rejected() -> None:
    with pytest.raises(HTTPException) as exc:
        await get_current_user(None)
    assert exc.value.status_code == 401


class _FakeJWKSEndpoint:
    """Stands in for the network under the real JWKS client, with a movable clock."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.failing = False
        self.serving_html = False
        self.fetches = 0
        self._clock_offset = 0.0
        real_monotonic = time.monotonic
        monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + self._clock_offset)
        monkeypatch.setattr(urllib.request.OpenerDirector, "open", self._open)
        monkeypatch.setattr("auth._jwks_client", None)
        monkeypatch.setattr("auth.settings.supabase_url", "https://project.example.invalid")

    def _open(self, *_args: object, **_kwargs: object) -> io.BytesIO:
        self.fetches += 1
        if self.failing:
            raise URLError("endpoint down")
        if self.serving_html:
            return io.BytesIO(b"<html>Down for maintenance</html>")
        jwk = ECAlgorithm.to_jwk(_PUBLIC_KEY, as_dict=True) | {"kid": "current", "use": "sig"}
        return io.BytesIO(json.dumps({"keys": [jwk]}).encode())

    def advance(self, seconds: float) -> None:
        self._clock_offset += seconds


@pytest.fixture
def jwks_endpoint(monkeypatch: pytest.MonkeyPatch) -> _FakeJWKSEndpoint:
    return _FakeJWKSEndpoint(monkeypatch)


async def _send_unknown_kids() -> None:
    for i in range(20):
        with pytest.raises(HTTPException) as exc:
            await get_current_user(_bearer(_make_token(kid=f"unknown-{i}")))
        assert exc.value.status_code == 401


async def _assert_current_key_accepted() -> None:
    user = await get_current_user(_bearer(_make_token(kid="current")))
    assert user["user_id"] == USER_ID


@pytest.mark.asyncio
async def test_unknown_kids_share_one_fetch_while_endpoint_healthy(
    jwks_endpoint: _FakeJWKSEndpoint,
) -> None:
    await _send_unknown_kids()
    assert jwks_endpoint.fetches == 1


@pytest.mark.asyncio
async def test_unknown_kids_share_one_fetch_while_endpoint_serves_html(
    jwks_endpoint: _FakeJWKSEndpoint,
) -> None:
    jwks_endpoint.serving_html = True
    await _send_unknown_kids()
    assert jwks_endpoint.fetches == 1


@pytest.mark.asyncio
async def test_each_failed_fetch_starts_one_window_that_refused_requests_do_not_extend(
    jwks_endpoint: _FakeJWKSEndpoint,
) -> None:
    jwks_endpoint.failing = True
    await _send_unknown_kids()
    assert jwks_endpoint.fetches == 1

    jwks_endpoint.advance(6)
    await _send_unknown_kids()
    assert jwks_endpoint.fetches == 2

    jwks_endpoint.failing = False
    jwks_endpoint.advance(3)
    await _send_unknown_kids()
    assert jwks_endpoint.fetches == 2

    jwks_endpoint.advance(3)
    await _assert_current_key_accepted()


@pytest.mark.asyncio
async def test_unknown_kids_share_one_fetch_while_endpoint_fails_with_cached_keys(
    jwks_endpoint: _FakeJWKSEndpoint,
) -> None:
    await _assert_current_key_accepted()
    jwks_endpoint.failing = True
    jwks_endpoint.advance(60)  # past PyJWT's cooldown, within its key cache lifespan

    await _send_unknown_kids()

    assert jwks_endpoint.fetches == 2
    await _assert_current_key_accepted()
