"""Connector-token lifecycle.

Tokens are minted by the web app's ``POST /connect/token`` endpoint and
looked up by the MCP server's auth middleware. Tokens carry an
``expires_at`` (default 90 days, configurable via
``CONNECTOR_TOKEN_TTL_DAYS``), a ``last_used_at`` stamp, and a
``revoked_at`` flag. The lookup RPC filters expired/revoked rows so the
MCP layer transparently sees them as 401s. The database hashes the token on
insert and on lookup, so the table never holds the raw value.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from lib import db
from lib.settings import settings as lib_settings

TOKEN_BYTES = 32
# Everything but ``token``, which holds the credential's hash.
TOKEN_METADATA_COLUMNS = "id,created_at,last_used_at,expires_at,revoked_at"


def mint_token(user_id: str, jwt_token: str) -> dict[str, Any]:
    """Generate a 256-bit URL-safe bearer token, persist it, return it.

    Returns ``{"token", "created_at", "expires_at"}``. ``expires_at`` is
    set to ``now() + connector_token_ttl_days``.
    """
    token = secrets.token_urlsafe(TOKEN_BYTES)
    expires_at = datetime.now(UTC) + timedelta(
        days=lib_settings.connector_token_ttl_days
    )
    row = db.insert_connector_token(
        user_id, jwt_token, token, expires_at.isoformat()
    )
    return {
        "token": token,
        "created_at": row.get("created_at"),
        "expires_at": row.get("expires_at"),
    }


def lookup_token(token: str) -> str | None:
    """Resolve a bearer token to its user_id via the security-definer RPC.

    The RPC filters expired and revoked tokens — those collapse to NULL,
    same as an unknown token — and stamps ``last_used_at`` on a hit.
    Returns the user_id as ``str`` or ``None``.
    """
    return db.find_connector_token_user(token)


def list_tokens(user_id: str, jwt_token: str) -> list[dict[str, Any]]:
    """Return the caller's tokens (RLS scopes by user_id).

    Never returns the raw ``token`` value — only metadata for the
    settings page (id, created_at, last_used_at, expires_at, revoked_at).
    """
    return db.list_connector_tokens(user_id, jwt_token, TOKEN_METADATA_COLUMNS)


def revoke_token(user_id: str, jwt_token: str, token_id: str) -> dict[str, Any]:
    """Set ``revoked_at = now()`` on the caller's token.

    RLS prevents revoking another user's token even if they guess the id;
    the defensive ``.eq("user_id", user_id)`` filter is belt-and-braces.
    Raises ``LookupError`` when no row matched (route layer maps to 404).
    """
    now = datetime.now(UTC).isoformat()
    row = db.revoke_connector_token(user_id, jwt_token, token_id, now)
    if row is None:
        raise LookupError("token not found")
    return row
