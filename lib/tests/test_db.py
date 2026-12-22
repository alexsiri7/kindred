"""Tests for the per-request user JWT minted by ``db.user_client``.

Without these, an ``aud`` or ``role`` typo silently breaks RLS — PostgREST
returns empty data, not an error, and tools just go quiet.
"""

from __future__ import annotations

from datetime import UTC, datetime

import jwt
import pytest

from lib import db
from lib import settings as settings_module

JWT_SECRET = "test-jwt-secret-needs-to-be-at-least-32-bytes-long"
USER_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def _supabase_jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module.settings, "supabase_jwt_secret", JWT_SECRET)


@pytest.fixture(autouse=True)
def _supabase_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # user_client() builds a real SyncPostgrestClient, which validates its
    # base_url eagerly even though these tests never send a request.
    monkeypatch.setattr(settings_module.settings, "supabase_url", "https://example.supabase.co")
    monkeypatch.setattr(settings_module.settings, "supabase_anon_key", "test-anon-key")


def test_user_client_jwt_signed_with_supabase_jwt_secret(
    _supabase_jwt_secret: None,
) -> None:
    token = db._supabase_user_jwt(USER_ID)
    payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], audience="authenticated")
    assert payload["sub"] == USER_ID


def test_user_client_jwt_role_and_aud_are_authenticated(
    _supabase_jwt_secret: None,
) -> None:
    """Both claims must be ``authenticated`` or PostgREST 401s the request."""
    token = db._supabase_user_jwt(USER_ID)
    payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], audience="authenticated")
    assert payload["role"] == "authenticated"
    assert payload["aud"] == "authenticated"


def test_user_client_jwt_short_ttl(_supabase_jwt_secret: None) -> None:
    """5-minute TTL prevents long-lived JWT reuse across requests."""
    before = int(datetime.now(UTC).timestamp())
    token = db._supabase_user_jwt(USER_ID)
    payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], audience="authenticated")
    ttl = payload["exp"] - before
    assert 0 < ttl <= 5 * 60 + 5  # +5s tolerance for slow CI clocks


def test_user_client_raises_when_secret_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module.settings, "supabase_jwt_secret", "")
    with pytest.raises(RuntimeError, match="SUPABASE_JWT_SECRET"):
        db._supabase_user_jwt(USER_ID)


def test_user_client_attaches_jwt_in_its_own_headers(
    _supabase_jwt_secret: None,
) -> None:
    """``user_client`` (MCP flow, no explicit JWT) carries the minted JWT in
    its own ``Authorization`` header, not on a shared/mutated client."""
    client = db.user_client(USER_ID, None)
    auth_header = client.headers["Authorization"]
    assert auth_header.startswith("Bearer ")
    payload = jwt.decode(
        auth_header.removeprefix("Bearer "),
        JWT_SECRET,
        algorithms=["HS256"],
        audience="authenticated",
    )
    assert payload["sub"] == USER_ID


def test_user_client_passes_through_provided_jwt() -> None:
    """``user_client(uid, jwt)`` (web flow) attaches the caller-supplied JWT verbatim."""
    client = db.user_client(USER_ID, "caller-supplied-jwt")
    assert client.headers["Authorization"] == "Bearer caller-supplied-jwt"


def test_user_client_returns_distinct_clients_per_call() -> None:
    """Each call must return its own client — never a shared/cached one,
    or concurrent requests can race and send another user's JWT (SEC-001)."""
    first = db.user_client(USER_ID, "jwt-a")
    second = db.user_client(USER_ID, "jwt-b")
    assert first is not second
    assert first.headers["Authorization"] == "Bearer jwt-a"
    assert second.headers["Authorization"] == "Bearer jwt-b"
