"""POST /search — semantic search via match_entries RPC.

The query travels in the body: URLs end up in access and proxy logs (SEC-010).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from lib.services import entries as entries_service
from pydantic import BaseModel

from auth import get_current_user

router = APIRouter(prefix="/search", tags=["search"])


class SearchRequest(BaseModel):
    q: str
    limit: int = 5


@router.post("")
def search(
    body: SearchRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    try:
        return entries_service.search_entries(
            user["user_id"], user["jwt"], body.q, body.limit
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
