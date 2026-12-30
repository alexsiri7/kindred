"""Account settings, data export, and account deletion.

Settings (timezone, transcript_enabled, crisis_disclaimer_acknowledged_at) live in
``auth.users.user_metadata`` to avoid a 5th application table for scalar user
preferences. ``get_settings`` reads the stored metadata from GoTrue
(``GET /auth/v1/user``), not the JWT claims, which are fixed when the token is
issued. ``update_settings`` changes only the supplied fields via the
``update_my_settings`` security-definer RPC; ``delete_account`` calls the
``delete_my_account`` one. Export reads the account itself from GoTrue and
everything else through PostgREST.
"""

from __future__ import annotations

from typing import Any

from lib import db
from lib.services import tokens


def _settings_response(meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "timezone": meta.get("timezone"),
        "transcript_enabled": meta.get("transcript_enabled", True),
        "crisis_disclaimer_acknowledged_at": meta.get("crisis_disclaimer_acknowledged_at"),
    }


def get_settings(jwt_token: str) -> dict[str, Any]:
    return _settings_response(db.get_auth_user(jwt_token).get("user_metadata") or {})


def update_settings(
    user_id: str, jwt_token: str, patch: dict[str, Any]
) -> dict[str, Any]:
    stored = db.update_my_settings(user_id, jwt_token, patch)
    return _settings_response(stored)


def export_account(user_id: str, jwt_token: str) -> dict[str, Any]:
    """Everything stored about the user, or an error: never a partial export.

    Left out on purpose: stored credential hashes, and the embedding vectors,
    which are computed from the summaries.
    """

    def rows(table: str, columns: str = "*") -> list[dict[str, Any]]:
        # Read in id order, which is random; list oldest first.
        return sorted(
            db.fetch_all_rows(user_id, jwt_token, table, columns),
            key=lambda row: str(row["created_at"]),
        )

    profile = db.get_auth_user(jwt_token)
    # Occurrences first: the entry and pattern each one points to already exist,
    # so the later reads include them even if a session is being saved now.
    occurrences = rows("pattern_occurrences")
    return {
        "user_id": user_id,
        "profile": profile,
        "settings": _settings_response(profile.get("user_metadata") or {}),
        "entries": rows("entries"),
        "patterns": rows("patterns"),
        "pattern_occurrences": occurrences,
        "search_texts": db.fetch_all_rows(
            user_id, jwt_token, "entry_embeddings", "entry_id,content", key="entry_id"
        ),
        "connector_tokens": rows("connector_tokens", tokens.TOKEN_METADATA_COLUMNS),
        "oauth_grants": db.list_oauth_grants(user_id, jwt_token),
    }


def delete_account(user_id: str, jwt_token: str) -> None:
    db.delete_account(user_id, jwt_token)
