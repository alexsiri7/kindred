"""Shared in-memory state for the MCP OAuth 2.1 flow.

Four bounded dicts back the seven endpoints in ``oauth.py``. Expired entries
are lazily purged on every store/retrieve, and each dict is hard-capped at
``MAX_ENTRIES_PER_DICT`` to avoid unbounded growth. At the cap, the stores an
unauthenticated caller can fill (``oauth_sessions``, ``registered_clients``)
evict their oldest unused entry; the others raise ``StoreFullError``. Long-lived stores
(``refresh_tokens`` and ``registered_clients``) are persisted to Supabase
and hydrated at startup (see ``services/oauth_store.py``).
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

MAX_ENTRIES_PER_DICT = 10_000

# Lock protecting all mutable state dicts below against concurrent access
# from threadpool-dispatched sync endpoints.
_state_lock = threading.Lock()

Entry = dict[str, Any]

# server_state -> {
#   client_state, redirect_uri, code_challenge, code_challenge_method,
#   client_id, scope, supabase_code_verifier, expires_at
# }
oauth_sessions: dict[str, Entry] = {}

# auth_code -> {
#   user_id, email, code_challenge, code_challenge_method, redirect_uri,
#   client_id, scope, expires_at
# }
auth_codes: dict[str, Entry] = {}

# client_id -> {
#   client_id, client_secret, redirect_uris, client_name, grant_types,
#   response_types, token_endpoint_auth_method, scope
# }
# client_secret is the hash_credential() of the secret, never the secret itself.
registered_clients: dict[str, Entry] = {}

# hash_credential(refresh_token) -> {
#   user_id, email, client_id, scope, expires_at,
#   family_id: hash_credential(first refresh token of the login)
# }
refresh_tokens: dict[str, Entry] = {}


def hash_credential(value: str) -> str:
    """Lowercase hex SHA-256; must match ``credential_hash`` in migration 010."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _is_expired(entry: Entry, now_ts: float, now_dt: datetime) -> bool:
    exp = entry.get("expires_at")
    if exp is None:
        return False
    if isinstance(exp, datetime):
        return now_dt > exp
    # numeric (epoch seconds)
    return bool(now_ts > exp)


def _cleanup_expired(store: dict[str, Entry]) -> None:
    """Remove entries whose ``expires_at`` is in the past.

    Entries may store ``expires_at`` as either a timezone-aware ``datetime``
    or a ``float`` (Unix epoch). Entries without ``expires_at`` (e.g.
    registered clients) are never removed by this function.
    """
    now_ts = time.time()
    now_dt = datetime.now(UTC)
    expired_keys = [k for k, v in store.items() if _is_expired(v, now_ts, now_dt)]
    for k in expired_keys:
        del store[k]
    if expired_keys:
        logger.debug("oauth_state: purged %d expired entries", len(expired_keys))


class StoreFullError(Exception):
    """Raised when a bounded dict is at MAX_ENTRIES_PER_DICT with nothing evictable."""


def _evictable_key(store: dict[str, Entry]) -> str | None:
    """Oldest entry an unauthenticated caller could have created, if any.

    Auth codes and refresh tokens require a verified user, so a client one of
    them refers to is in real use and is kept. Caller holds ``_state_lock``.

    Expired grants are purged first: they no longer protect their client, as in
    the persisted table's own pruning.
    """
    if store is oauth_sessions:
        return next(iter(store), None)
    if store is registered_clients:
        granted: set[Any] = set()
        for grants in (auth_codes, refresh_tokens):
            _cleanup_expired(grants)
            granted.update(entry.get("client_id") for entry in grants.values())
        return next((client_id for client_id in store if client_id not in granted), None)
    return None


def cleanup_and_store(store: dict[str, Entry], key: str, value: Entry) -> None:
    """Purge expired entries, enforce size cap, then insert *key*: *value*."""
    with _state_lock:
        _cleanup_expired(store)
        if len(store) >= MAX_ENTRIES_PER_DICT:
            victim = _evictable_key(store)
            if victim is None:
                raise StoreFullError(f"OAuth state store is full ({MAX_ENTRIES_PER_DICT} entries)")
            del store[victim]
            logger.warning("oauth_state: store full, evicted oldest unused entry")
        store[key] = value


def cleanup_and_get(store: dict[str, Entry], key: str) -> Entry | None:
    """Purge expired entries, then return the entry for *key* (or ``None``)."""
    with _state_lock:
        _cleanup_expired(store)
        return store.get(key)


def cleanup_and_pop(store: dict[str, Entry], key: str) -> Entry | None:
    """Purge expired entries, then pop and return the entry for *key* (or ``None``)."""
    with _state_lock:
        _cleanup_expired(store)
        return store.pop(key, None)
