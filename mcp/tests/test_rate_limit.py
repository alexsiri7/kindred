"""Unit tests for the MCP server's rate-limit configuration."""

from __future__ import annotations

import pytest

import rate_limit
from rate_limit import _parse_per_tool_config

# ---------------------------------------------------------------------------
# _parse_per_tool_config
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a:10,b:20", {"a": 10, "b": 20}),
        ("", {}),
        ("   ", {}),
        ("  search_entries:10  ", {"search_entries": 10}),
        ("a:1,,b:2", {"a": 1, "b": 2}),  # blank pair tolerated
    ],
)
def test_parse_per_tool_config_valid(raw: str, expected: dict[str, int]) -> None:
    assert _parse_per_tool_config(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "a:not_an_int",
        "no_colon_at_all",
        ":10",  # empty name
        "a:1:extra",  # too many colons
    ],
)
def test_parse_per_tool_config_malformed_raises(raw: str) -> None:
    with pytest.raises(ValueError):
        _parse_per_tool_config(raw)


# ---------------------------------------------------------------------------
# Module-level default limiter helpers
# ---------------------------------------------------------------------------


def test_default_limiter_caches_and_reset_for_tests() -> None:
    rate_limit.reset_for_tests()
    first = rate_limit.default_limiter()
    second = rate_limit.default_limiter()
    assert first is second
    rate_limit.reset_for_tests()
    third = rate_limit.default_limiter()
    assert third is not first
