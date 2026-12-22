"""SEC-012: every response carries the security headers, whichever layer made it."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from main import app


@pytest.mark.parametrize(
    ("method", "path", "request_headers", "status"),
    [
        ("GET", "/healthz", {}, 200),
        ("GET", "/entries", {}, 401),
        (
            "OPTIONS",
            "/entries",
            {
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
            },
            200,
        ),
    ],
    ids=["ok", "unauthenticated", "cors-preflight"],
)
def test_security_headers_are_sent(
    method: str, path: str, request_headers: dict[str, str], status: int
) -> None:
    res = TestClient(app).request(method, path, headers=request_headers)
    assert res.status_code == status
    assert "default-src 'none'" in res.headers["content-security-policy"]
    assert res.headers["strict-transport-security"] == "max-age=31536000"
    assert res.headers["x-frame-options"] == "DENY"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["referrer-policy"] == "no-referrer"
