"""Tests for ConnectorTokenVerifier + JWT auth helpers + middleware 401."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt
import pytest
from lib import db
from lib.services import tokens

import auth
import settings as settings_module
from auth import ConnectorTokenVerifier, resolve_user_id_from_jwt, validate_secret_key

SECRET = "test-secret-needs-to-be-at-least-32-bytes-long"
USER_ID = "11111111-2222-3333-4444-555555555555"


@pytest.mark.asyncio
async def test_verify_token_unknown_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tokens, "lookup_token", lambda _t: None)
    verifier = ConnectorTokenVerifier()
    assert await verifier.verify_token("does-not-exist") is None


@pytest.mark.asyncio
async def test_lookup_token_rpc_none_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Anon RPC returning NULL → verifier returns None (no exception)."""

    class _RpcResp:
        data = None

    class _RpcChain:
        def execute(self) -> _RpcResp:
            return _RpcResp()

    class _Client:
        def rpc(self, _name: str, _params: dict[str, Any]) -> _RpcChain:
            return _RpcChain()

    monkeypatch.setattr(db, "anon_client", lambda: _Client())
    assert tokens.lookup_token("missing") is None
    verifier = ConnectorTokenVerifier()
    assert await verifier.verify_token("missing") is None


@pytest.mark.asyncio
async def test_verify_token_none_when_lookup_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lifecycle (#41): RPC returns NULL for revoked OR expired tokens — the
    verifier returns None, the middleware translates that to 401. No MCP
    code change is needed for the lifecycle work; the RPC handles it.
    """
    monkeypatch.setattr(tokens, "lookup_token", lambda _t: None)
    verifier = ConnectorTokenVerifier()
    assert await verifier.verify_token("revoked-or-expired-token") is None


@pytest.mark.asyncio
async def test_verify_token_known_returns_access_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = "11111111-2222-3333-4444-555555555555"

    def _fake_lookup(_t: str) -> str:
        return user_id

    monkeypatch.setattr(tokens, "lookup_token", _fake_lookup)
    verifier = ConnectorTokenVerifier()
    token = await verifier.verify_token("good-token")
    assert token is not None
    assert token.client_id == user_id
    assert token.scopes == ["user"]
    assert token.expires_at is None


# ---------------------------------------------------------------------------
# JWT helper
# ---------------------------------------------------------------------------


BASE = "https://test.example.com"


@pytest.fixture
def _jwt_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module.settings, "secret_key", SECRET)
    monkeypatch.setattr(settings_module.settings, "mcp_base_url", BASE)


def _jwt(secret: str = SECRET, *, omit: tuple[str, ...] = (), **overrides: Any) -> str:
    """A token with every claim valid, except for what the caller omits or overrides."""
    claims = {
        "iss": BASE,
        "aud": "mcp",
        "sub": USER_ID,
        "exp": datetime.now(UTC) + timedelta(hours=1),
        **overrides,
    }
    return jwt.encode({k: v for k, v in claims.items() if k not in omit}, secret, algorithm="HS256")


@pytest.mark.usefixtures("_jwt_settings")
def test_resolve_user_id_from_jwt_valid() -> None:
    assert resolve_user_id_from_jwt(_jwt()) == USER_ID


@pytest.mark.usefixtures("_jwt_settings")
def test_resolve_user_id_from_jwt_expired() -> None:
    token = _jwt(exp=datetime.now(UTC) - timedelta(hours=1))
    assert resolve_user_id_from_jwt(token) is None


@pytest.mark.usefixtures("_jwt_settings")
def test_resolve_user_id_from_jwt_wrong_secret() -> None:
    token = _jwt("another-secret-also-needs-to-be-at-least-32-bytes")
    assert resolve_user_id_from_jwt(token) is None


@pytest.mark.usefixtures("_jwt_settings")
def test_resolve_user_id_from_jwt_no_secret_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module.settings, "secret_key", "")
    assert resolve_user_id_from_jwt(_jwt()) is None


@pytest.mark.usefixtures("_jwt_settings")
@pytest.mark.parametrize(
    ("omit", "overrides"),
    [
        (("exp",), {}),
        ((), {"aud": "authenticated"}),
        ((), {"iss": "https://other.example.com"}),
        (("aud",), {}),
        (("iss",), {}),
    ],
)
def test_resolve_user_id_from_jwt_rejects_bad_claims(
    omit: tuple[str, ...], overrides: dict[str, str]
) -> None:
    assert resolve_user_id_from_jwt(_jwt(omit=omit, **overrides)) is None


@pytest.mark.usefixtures("_jwt_settings")
@pytest.mark.parametrize(
    ("cutoff_in", "omit", "expected"),
    [
        (timedelta(days=1), ("aud", "iss"), USER_ID),
        (timedelta(days=-1), ("aud", "iss"), None),
        (timedelta(days=1), ("aud", "iss", "exp"), None),
    ],
)
def test_token_without_aud_and_iss_is_honoured_only_until_cutoff(
    monkeypatch: pytest.MonkeyPatch,
    cutoff_in: timedelta,
    omit: tuple[str, ...],
    expected: str | None,
) -> None:
    monkeypatch.setattr(auth, "LEGACY_JWT_CUTOFF", datetime.now(UTC) + cutoff_in)
    assert resolve_user_id_from_jwt(_jwt(omit=omit)) == expected


# ---------------------------------------------------------------------------
# SECRET_KEY rules
# ---------------------------------------------------------------------------

SUPABASE_SECRET = "supabase-jwt-secret-of-more-than-32-bytes"


@pytest.mark.parametrize("key", ["k" * 31, SUPABASE_SECRET])
def test_server_refuses_to_start_with_unsafe_secret_key(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    from main import build_app

    monkeypatch.setattr(settings_module.settings, "supabase_jwt_secret", SUPABASE_SECRET)
    monkeypatch.setattr(settings_module.settings, "secret_key", key)
    with pytest.raises(ValueError, match="SECRET_KEY") as exc:
        build_app()
    assert key not in str(exc.value)


@pytest.mark.parametrize("key", ["k" * 32, ""])
def test_validate_secret_key_accepts(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    monkeypatch.setattr(settings_module.settings, "supabase_jwt_secret", "")
    monkeypatch.setattr(settings_module.settings, "secret_key", key)
    validate_secret_key()


# ---------------------------------------------------------------------------
# Middleware: 401 + WWW-Authenticate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_middleware_returns_401_with_www_authenticate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings_module.settings, "mcp_base_url", "https://test.example.com")
    from main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        res = await c.post("/mcp/")
    assert res.status_code == 401
    www_auth = res.headers.get("www-authenticate", "")
    assert www_auth.startswith("Bearer realm=")
    assert (
        'resource_metadata="https://test.example.com/.well-known/oauth-protected-resource"'
        in www_auth
    )
