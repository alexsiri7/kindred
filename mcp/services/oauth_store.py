"""Persistence layer for MCP OAuth 2.1 token stores (issue #125).

Wraps the two long-lived in-memory dicts in oauth_state:
  - refresh_tokens (30-day TTL): written on every token issuance/refresh,
    deleted on consumption, expired rows purged and the rest loaded at startup.
  - registered_clients (no TTL): written on /oauth/register and again on each
    login. Every write also prunes the oldest clients without a live refresh
    token beyond the cap (013). Loaded at startup.

Uses the security-definer RPC functions from 005_oauth_token_rpcs.sql. These
tables hold server-only OAuth state, so the RPCs are called with a dedicated
server-side client built from SUPABASE_SERVICE_ROLE_KEY (mcp only — the key is
never exposed to the web app or browser). This is the single, gated exception
to the #44 service-role boundary; see scripts/gates.sh.
The tables hold only SHA-256 hashes of refresh tokens and client secrets.
All reads/writes are synchronous blocking calls (called from async FastAPI handlers).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from functools import lru_cache
from typing import Any, cast

from supabase import Client, create_client

from oauth_state import hash_credential
from settings import settings

logger = logging.getLogger(__name__)


class PersistenceDisabledError(RuntimeError):
    """SUPABASE_SERVICE_ROLE_KEY is not configured: state lives in memory only."""


class StoreUnavailableError(Exception):
    """The database call failed, so its outcome is unknown."""


@lru_cache(maxsize=1)
def _client() -> Client:
    """Server-only Supabase client for the OAuth persistence RPCs.

    Deliberately separate from ``lib.db`` clients: it is never shared with
    user-scoped code paths and never has a user JWT attached. There is no
    fallback to the anon key — if the key is missing, this logs an error and
    raises ``PersistenceDisabledError``, and callers continue with in-memory state.
    """
    key = settings.supabase_service_role_key
    if not key:
        logger.error(
            "oauth_store: SUPABASE_SERVICE_ROLE_KEY is not configured — "
            "OAuth token persistence is disabled"
        )
        raise PersistenceDisabledError("SUPABASE_SERVICE_ROLE_KEY is not configured")
    return create_client(settings.supabase_url, key)


def _stored_hash(value: str) -> str:
    """The hash for a stored credential column.

    A server can start before migration 010 has hashed the rows, so a value may
    still be raw. A raw value never looks like a hash.
    """
    return value if re.fullmatch(r"[0-9a-f]{64}", value) else hash_credential(value)


# ---------------------------------------------------------------------------
# refresh_tokens
# ---------------------------------------------------------------------------


def save_refresh_token(token: str, entry: dict[str, Any]) -> None:
    """Upsert a refresh token record. Called after every token issuance.

    Takes the raw token; the database stores its hash.
    """
    expires_at = entry["expires_at"]
    if isinstance(expires_at, datetime):
        expires_at = expires_at.isoformat()
    issued_at = entry.get("access_token_issued_at")
    if isinstance(issued_at, datetime):
        issued_at = issued_at.isoformat()
    try:
        _client().rpc(
            "upsert_oauth_refresh_token",
            {
                "p_token": token,
                "p_user_id": entry["user_id"],
                "p_email": entry.get("email"),
                "p_client_id": entry["client_id"],
                "p_scope": entry.get("scope", "mcp"),
                "p_expires_at": expires_at,
                "p_access_token_issued_at": issued_at,
            },
        ).execute()
    except Exception:
        logger.exception(
            "oauth_store: failed to persist refresh token for user %s", entry.get("user_id")
        )


def delete_refresh_token(token: str) -> bool:
    """Delete a refresh token on consumption (token rotation).

    Takes the raw token; the database hashes it to find the row.

    Returns False when the DB held no row for the token, and the caller must
    refuse the grant. Either it was revoked behind this process's in-memory
    store (the account-deletion cascade), or ``save_refresh_token`` failed when
    it was issued; the two are indistinguishable here, so a live user in the
    second case has to re-authorise. Returns True when persistence is disabled,
    since the token then exists in memory only.

    Raises ``StoreUnavailableError`` when the delete fails: the row may survive
    and be loaded again at the next startup.
    """
    try:
        res = _client().rpc("delete_oauth_refresh_token", {"p_token": token}).execute()
    except PersistenceDisabledError:
        return True
    except Exception as exc:
        logger.exception(
            "oauth_store: failed to delete refresh token %s", hash_credential(token)[:8]
        )
        raise StoreUnavailableError from exc
    return res.data is not False


def revoke_refresh_token_family(family_id: str, live_token_hash: str) -> None:
    """Delete every persisted refresh token of a login.

    The live token is also matched by its own hash, because a row saved before
    migration 015 ran has no family.

    Raises ``StoreUnavailableError`` when the delete fails.
    """
    try:
        _client().rpc(
            "revoke_oauth_refresh_token_family",
            {"p_family_id": family_id, "p_token_hash": live_token_hash},
        ).execute()
    except PersistenceDisabledError:
        return
    except Exception as exc:
        logger.exception("oauth_store: failed to revoke refresh token family %s", family_id[:8])
        raise StoreUnavailableError from exc


def load_refresh_tokens() -> dict[str, dict[str, Any]]:
    """Purge expired refresh tokens from DB and load the rest, keyed by token hash.

    Called at startup.
    """
    try:
        res = _client().rpc("load_oauth_refresh_tokens", {}).execute()
        rows = cast(list[dict[str, Any]], res.data or [])
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            token_hash = _stored_hash(row.pop("token"))
            # Null, or absent if migration 015 has not run yet: see that column's comment.
            row["family_id"] = row.get("family_id") or token_hash
            # Re-parse datetime strings to datetime objects to match in-memory format
            for field in ("expires_at", "access_token_issued_at", "created_at"):
                val = row.get(field)
                if val and isinstance(val, str):
                    try:
                        row[field] = datetime.fromisoformat(val)
                    except ValueError:
                        pass
            result[token_hash] = row
        logger.info("oauth_store: loaded %d refresh token(s) from DB", len(result))
        return result
    except Exception:
        logger.exception("oauth_store: failed to load refresh tokens; starting with empty store")
        return {}


# ---------------------------------------------------------------------------
# registered_clients
# ---------------------------------------------------------------------------


def save_registered_client(client_id: str, entry: dict[str, Any]) -> None:
    """Upsert a registered client record. Called on /oauth/register and on login.

    ``entry["client_secret"]`` is already hashed, as in ``registered_clients``.
    """
    # The columns are NOT NULL, and a registration may send these two as null.
    grant_types = entry.get("grant_types") or ["authorization_code"]
    response_types = entry.get("response_types") or ["code"]
    try:
        _client().rpc(
            "upsert_oauth_registered_client",
            {
                "p_client_id": client_id,
                "p_client_secret": entry["client_secret"],
                "p_redirect_uris": entry.get("redirect_uris", []),
                "p_client_name": entry.get("client_name", ""),
                "p_grant_types": grant_types,
                "p_response_types": response_types,
                "p_token_endpoint_auth_method": entry.get(
                    "token_endpoint_auth_method", "client_secret_post"
                ),
                "p_scope": entry.get("scope", "mcp"),
            },
        ).execute()
    except Exception:
        logger.exception("oauth_store: failed to persist registered client %s", client_id)


def _redirect_uri_list(stored: Any) -> list[Any]:
    """A persisted ``redirect_uris`` value as the list exact matching needs.

    Rows written before #156 hold the list as a JSON-encoded string, and
    registrations before #146 could store something other than a list; those
    match no redirect URI, so the client has to register again.
    """
    uris = json.loads(stored) if isinstance(stored, str) else stored
    return uris if isinstance(uris, list) else []


def load_registered_clients() -> dict[str, dict[str, Any]]:
    """Load registered clients from DB. Called at startup.

    Ordered by the RPC: clients with a live refresh token, then newest first.
    """
    try:
        res = _client().rpc("load_oauth_registered_clients", {}).execute()
        rows = cast(list[dict[str, Any]], res.data or [])
        result = {
            row["client_id"]: {
                **row,
                "client_secret": _stored_hash(row["client_secret"]),
                "redirect_uris": _redirect_uri_list(row["redirect_uris"]),
            }
            for row in rows
        }
        logger.info("oauth_store: loaded %d registered client(s) from DB", len(result))
        return result
    except Exception:
        logger.exception(
            "oauth_store: failed to load registered clients; starting with empty store"
        )
        return {}
