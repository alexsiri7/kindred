from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

# Set before settings is imported: a developer's .env must never reach the tests.
for _name in (
    "SUPABASE_URL",
    "SUPABASE_ANON_KEY",
    "SUPABASE_JWT_SECRET",
    "SUPABASE_SERVICE_ROLE_KEY",
    "REQUESTY_API_KEY",
    "SENTRY_DSN",
    "SECRET_KEY",
    "MCP_BASE_URL",
    "MCP_ALLOWED_HOSTS",
    "RAILWAY_ENVIRONMENT_NAME",
):
    os.environ[_name] = ""

import rate_limit  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_limiters() -> Iterator[None]:
    """All tests share one source address, so limiter counts must not leak between them."""
    rate_limit.reset_for_tests()
    yield
    rate_limit.reset_for_tests()
