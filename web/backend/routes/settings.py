"""User-facing settings, data export, and account deletion."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from lib.services import account
from pydantic import BaseModel

from auth import get_current_user

router = APIRouter(tags=["settings"])


class SettingsPatch(BaseModel):
    timezone: str | None = None
    transcript_enabled: bool | None = None
    crisis_disclaimer_acknowledged_at: str | None = None


@router.get("/settings")
def get_settings(
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    return account.get_settings(user["jwt"])


@router.patch("/settings")
def update_settings(
    patch: SettingsPatch,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    return account.update_settings(
        user["user_id"], user["jwt"], patch.model_dump(exclude_none=True)
    )


@router.get("/export")
def export_data(
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    return account.export_account(user["user_id"], user["jwt"])


@router.delete("/account")
def delete_account(
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, str]:
    account.delete_account(user["user_id"], user["jwt"])
    return {"status": "deleted"}
