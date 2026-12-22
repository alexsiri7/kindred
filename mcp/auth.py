"""Connector-token bearer auth for the MCP server.

PRD step 3 specifies a connector-token fallback while we defer MCP OAuth 2.1
(PRD step 8). Tokens are minted via the web app's ``POST /connect/token`` route
and pasted by the user into their MCP client's connector config.

The user_id resolved from the bearer token is published into a
``contextvars.ContextVar`` by an ASGI middleware in ``main.py``, so tool bodies
can read ``current_user_id.get()`` without depending on internal SDK shape.

Future migration: replace ``ConnectorTokenVerifier`` with an OAuth 2.1
``AuthorizationServerProvider`` from ``mcp.server.auth`` once we ship step 8.
The ``TokenVerifier`` interface lets us swap without touching tool code.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from datetime import UTC, datetime

import jwt
from lib.services import tokens
from mcp.server.auth.provider import AccessToken, TokenVerifier

from settings import settings

current_user_id: ContextVar[str] = ContextVar("current_user_id")


class ConnectorTokenVerifier(TokenVerifier):
    """Look up bearer tokens in ``connector_tokens``; return AccessToken or None."""

    async def verify_token(self, token: str) -> AccessToken | None:
        # supabase-py is sync; wrap in to_thread so we don't block the loop.
        user_id = await asyncio.to_thread(tokens.lookup_token, token)
        if user_id is None:
            return None
        return AccessToken(
            token=token,
            client_id=user_id,
            scopes=["user"],
            expires_at=None,
        )


async def resolve_user_id(token: str) -> str | None:
    """Used by the ASGI middleware to populate the contextvar."""
    return await asyncio.to_thread(tokens.lookup_token, token)


JWT_AUDIENCE = "mcp"
MIN_SECRET_KEY_BYTES = 32  # RFC 7518 §3.2: an HS256 key must be at least 256 bits.
# Tokens issued before #159 have neither ``aud`` nor ``iss`` and live 7 days.
# After this date the constant and the branch that reads it can be deleted.
LEGACY_JWT_CUTOFF = datetime(2027, 1, 31, tzinfo=UTC)


def validate_secret_key() -> None:
    """Raise ``ValueError`` if ``SECRET_KEY`` is set but unsafe to sign JWTs with.

    An empty key is allowed: OAuth is then disabled and connector tokens still work.
    """
    key = settings.secret_key
    if not key:
        return
    if len(key.encode("utf-8")) < MIN_SECRET_KEY_BYTES:
        raise ValueError(f"SECRET_KEY must be at least {MIN_SECRET_KEY_BYTES} bytes")
    if key == settings.supabase_jwt_secret:
        raise ValueError("SECRET_KEY must differ from SUPABASE_JWT_SECRET")


def resolve_user_id_from_jwt(token: str) -> str | None:
    """Verify an access token minted by this server and return its ``sub`` (user_id).

    Returns ``None`` if the server has no ``SECRET_KEY`` or ``MCP_BASE_URL``, or if
    the signature, ``exp``, ``aud`` or ``iss`` is missing or wrong. Until
    ``LEGACY_JWT_CUTOFF``, a token with neither ``aud`` nor ``iss`` is accepted.
    """
    issuer = settings.mcp_base_url.rstrip("/")
    if not settings.secret_key or not issuer:
        return None
    try:
        payload = jwt.decode(
            token,
            settings.secret_key,
            algorithms=["HS256"],
            options={"require": ["exp", "sub"], "verify_aud": False},
        )
        is_legacy = "aud" not in payload and "iss" not in payload
        if not is_legacy or datetime.now(UTC) >= LEGACY_JWT_CUTOFF:
            jwt.decode(
                token,
                settings.secret_key,
                algorithms=["HS256"],
                audience=JWT_AUDIENCE,
                issuer=issuer,
            )
    except jwt.PyJWTError:
        return None
    return str(payload["sub"]) or None
