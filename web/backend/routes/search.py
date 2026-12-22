"""POST /search — semantic search via match_entries RPC.

The query travels in the body: URLs end up in access and proxy logs (SEC-010).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from lib.rate_limit import RateLimiter
from lib.services import entries as entries_service
from pydantic import BaseModel

from auth import get_current_user

router = APIRouter(prefix="/search", tags=["search"])

# Above the MCP default of 10: the Search page searches on every pause in typing.
SEARCHES_PER_MIN = 30
_limiter = RateLimiter(global_per_min=SEARCHES_PER_MIN, per_tool={}, disabled=False)


class SearchRequest(BaseModel):
    q: str
    limit: int = 5


@router.post("")
def search(
    body: SearchRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    decision = _limiter.check(user["user_id"], None)
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"too many searches; try again in {decision.retry_after_seconds} seconds",
            headers={"Retry-After": str(decision.retry_after_seconds)},
        )
    try:
        return entries_service.search_entries(
            user["user_id"], user["jwt"], body.q, body.limit
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
