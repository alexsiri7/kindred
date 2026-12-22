"""Startup maintenance for OAuth refresh-token sessions."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from oauth import JWT_EXPIRY_SECONDS
from oauth_state import _state_lock, refresh_tokens
from settings import settings

logger = logging.getLogger(__name__)

_PROACTIVE_REFRESH_BUFFER = timedelta(minutes=5)


def proactive_refresh() -> None:
    """On startup: scan loaded sessions and handle near-expiry or dead tokens.

    For each loaded refresh-token session:
    - If the refresh token is expired: log a warning and remove from memory.
      On their next request the client will receive a 401, prompting
      re-authentication.
    - If the access token is expired or within ``_PROACTIVE_REFRESH_BUFFER``:
      reset ``access_token_issued_at`` so the next ``POST /oauth/token`` call
      from the client unconditionally mints a fresh JWT (no refresh-token
      rotation — the client must still hold the old refresh token to request
      new tokens via the normal grant).

    This function is called once at startup inside ``build_app()``. When the
    persistent session store (planned in issue #125) is in place, it will run
    after sessions have been hydrated into ``refresh_tokens``. Until then it
    operates only on in-memory sessions established in the current process.
    It is a no-op when the dict is empty (fresh deployment, no persisted sessions).
    """
    if not settings.secret_key:
        logger.warning("proactive_refresh: SECRET_KEY not set, skipping")
        return

    now = datetime.now(UTC)
    access_cutoff = now + _PROACTIVE_REFRESH_BUFFER

    with _state_lock:
        keys = list(refresh_tokens.keys())
    # NOTE: mutations below are intentionally lock-free.
    # proactive_refresh() runs synchronously in build_app() before the ASGI
    # server starts accepting connections, so no concurrent request handlers
    # can race against us. If this is ever moved to a background task,
    # mutations must be re-protected with _state_lock.

    refreshed = 0
    dropped = 0
    for token_key in keys:
        try:
            entry = refresh_tokens.get(token_key)
            if entry is None:
                continue  # evicted between snapshot and iteration (defensive)

            # --- expired refresh token: drop it ---
            refresh_exp = entry.get("expires_at")
            if isinstance(refresh_exp, datetime) and now > refresh_exp:
                refresh_tokens.pop(token_key, None)
                logger.warning(
                    "proactive_refresh: refresh token for user %s expired at %s — "
                    "user must re-authenticate",
                    entry.get("user_id", "unknown"),
                    refresh_exp.isoformat(),
                )
                dropped += 1
                continue

            # --- near-expiry or expired access token: flag for refresh ---
            issued_at: datetime | None = entry.get("access_token_issued_at")
            if issued_at is None:
                continue  # old record without the field; skip until next normal refresh

            user_id = entry.get("user_id")
            if user_id is None:
                logger.warning(
                    "proactive_refresh: skipping entry %r — missing user_id",
                    token_key[:8],
                )
                continue

            access_exp = issued_at + timedelta(seconds=JWT_EXPIRY_SECONDS)
            if access_exp <= access_cutoff:
                # Reset the clock so the next POST /oauth/token sees this as needing
                # a fresh JWT. Actual JWT minting happens in _issue_token_response on
                # the client's next request — we cannot push a token without a round-trip.
                entry["access_token_issued_at"] = now - timedelta(seconds=JWT_EXPIRY_SECONDS)
                logger.info(
                    "proactive_refresh: flagged user %s for access token refresh "
                    "(old token expired at %s)",
                    user_id,
                    access_exp.isoformat(),
                )
                refreshed += 1

        except Exception:
            logger.warning(
                "proactive_refresh: unexpected error processing entry %r — skipping",
                token_key[:8],
                exc_info=True,
            )

    if refreshed or dropped:
        logger.info(
            "proactive_refresh complete: %d refreshed, %d dropped (expired refresh tokens)",
            refreshed,
            dropped,
        )
