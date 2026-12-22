"""User-facing settings, data export, and account deletion.

Settings (timezone, transcript_enabled) live in ``auth.users.user_metadata``
to avoid a 5th application table for what is, today, two scalar fields.
GET reads the stored metadata from GoTrue (``GET /auth/v1/user``), not the JWT
claims, which are fixed when the token is issued. PATCH changes only the supplied
fields via the ``update_my_settings`` security-definer RPC; DELETE calls the
``delete_my_account`` one. Export reads the account itself from GoTrue and
everything else through PostgREST.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from lib import db
from lib.services import tokens
from pydantic import BaseModel

from auth import get_current_user

router = APIRouter(tags=["settings"])


class SettingsPatch(BaseModel):
    timezone: str | None = None
    transcript_enabled: bool | None = None
    crisis_disclaimer_acknowledged_at: str | None = None


def _settings_response(meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "timezone": meta.get("timezone"),
        "transcript_enabled": meta.get("transcript_enabled", True),
        "crisis_disclaimer_acknowledged_at": meta.get("crisis_disclaimer_acknowledged_at"),
    }


@router.get("/settings")
def get_settings(
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    return _settings_response(db.get_auth_user(user["jwt"]).get("user_metadata") or {})


@router.patch("/settings")
def update_settings(
    patch: SettingsPatch,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    stored = db.update_my_settings(
        user["user_id"], user["jwt"], patch.model_dump(exclude_none=True)
    )
    return _settings_response(stored)


@router.get("/export")
def export_data(
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Everything stored about the user, or an error: never a partial export.

    Left out on purpose: stored credential hashes, and the embedding vectors,
    which are computed from the summaries.
    """
    user_id, jwt = user["user_id"], user["jwt"]

    def rows(table: str, columns: str = "*") -> list[dict[str, Any]]:
        # Read in id order, which is random; list oldest first.
        return sorted(
            db.fetch_all_rows(user_id, jwt, table, columns),
            key=lambda row: str(row["created_at"]),
        )

    profile = db.get_auth_user(jwt)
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
            user_id, jwt, "entry_embeddings", "entry_id,content", key="entry_id"
        ),
        "connector_tokens": rows("connector_tokens", tokens.TOKEN_METADATA_COLUMNS),
        "oauth_grants": db.list_oauth_grants(user_id, jwt),
    }


@router.delete("/account")
def delete_account(
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, str]:
    # The security-definer RPC deletes auth.users for auth.uid(); FK ON
    # DELETE CASCADE on every user-owned table cleans up app data atomically.
    db.user_client(user["user_id"], user["jwt"]).rpc("delete_my_account", {}).execute()
    return {"status": "deleted"}
