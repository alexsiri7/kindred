from __future__ import annotations

import time
from typing import Any

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKClient, PyJWKClientError

from settings import settings

_bearer = HTTPBearer(auto_error=False)

# Short, because while no keys are cached this also delays recovery for valid tokens.
_JWKS_FAILURE_COOLDOWN_SECONDS = 5.0


class _JWKSClient(PyJWKClient):
    """PyJWKClient that also limits refetching after a failed fetch.

    PyJWT's own cooldown for unknown key ids starts only after a successful fetch,
    so while the endpoint fails every unauthenticated token would trigger a request.
    """

    _last_failed_fetch: float | None = None

    def fetch_data(self) -> Any:
        if (
            self._last_failed_fetch is not None
            and time.monotonic() - self._last_failed_fetch < _JWKS_FAILURE_COOLDOWN_SECONDS
        ):
            raise PyJWKClientError("JWKS fetch failed recently; not retrying yet")
        try:
            return super().fetch_data()
        except Exception:
            self._last_failed_fetch = time.monotonic()
            raise


_jwks_client: _JWKSClient | None = None


def _get_jwks_client() -> _JWKSClient:
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = _JWKSClient(
            f"{settings.supabase_url.rstrip('/')}/auth/v1/.well-known/jwks.json"
        )
    return _jwks_client


async def get_current_user(
    cred: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict[str, Any]:
    if cred is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Bearer token required"
        )
    try:
        signing_key = _get_jwks_client().get_signing_key_from_jwt(cred.credentials)
        payload = jwt.decode(
            cred.credentials,
            signing_key,
            algorithms=["ES256"],
            audience="authenticated",
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token"
        ) from exc

    user_id: str = payload.get("sub", "")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Token missing subject"
        )
    return {
        "user_id": user_id,
        "email": payload.get("email"),
        "jwt": cred.credentials,
        "user_metadata": payload.get("user_metadata") or {},
    }
