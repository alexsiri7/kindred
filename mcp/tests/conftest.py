from __future__ import annotations

from collections.abc import Iterator

import pytest

import rate_limit


@pytest.fixture(autouse=True)
def _reset_limiters() -> Iterator[None]:
    """All tests share one source address, so limiter counts must not leak between them."""
    rate_limit.reset_for_tests()
    yield
    rate_limit.reset_for_tests()
