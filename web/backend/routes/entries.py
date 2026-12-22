"""GET /entries, GET /entries/:id, DELETE /entries/:id."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from lib.errors import InvalidInputError
from lib.services import entries as entries_service

from auth import get_current_user

router = APIRouter(prefix="/entries", tags=["entries"])


@router.get("")
def list_entries(
    limit: int = 20,
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    try:
        return entries_service.list_recent_entries(
            user["user_id"], user["jwt"], limit=limit
        )
    except InvalidInputError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


@router.get("/{entry_id}")
def get_entry(
    entry_id: UUID,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    try:
        return entries_service.get_entry_with_occurrences(
            user["user_id"], user["jwt"], str(entry_id)
        )
    except LookupError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="entry not found"
        ) from None


@router.delete("/{entry_id}", status_code=204)
def delete_entry(
    entry_id: UUID,
    user: dict[str, Any] = Depends(get_current_user),
) -> None:
    try:
        entries_service.delete_entry(user["user_id"], user["jwt"], str(entry_id))
    except LookupError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="entry not found"
        ) from None
