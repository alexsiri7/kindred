"""Rate limiting for the MCP server: per user (#42) and per source address (#149).

Without a cap a single client could drive unbounded ``search_entries`` calls
(Requesty embed + pgvector RPC) — a real cost and abuse risk in a multi-user
deployment. This module configures the shared ``lib.rate_limit.RateLimiter``
from the MCP settings: one global bucket per user covers all tool
invocations, plus optional per-tool buckets (default: ``search_entries``
10/min) for the expensive paths. Breaches surface as HTTP 429 with
``Retry-After`` from the ASGI middleware in ``middleware.py``.

The unauthenticated OAuth endpoints that create server state have no user to
key on, so ``oauth_limiter`` applies the same ``RateLimiter`` with the source
address as the user and the path as the tool.

Constraint on body buffering: the middleware assumes JSON-RPC request bodies
(``json_response=True``, ``stateless_http=True`` on FastMCP today). A
streaming/SSE transport would need a streaming-aware buffer.
"""

from __future__ import annotations

from lib.rate_limit import RateLimiter

from settings import settings


def _parse_per_tool_config(raw: str) -> dict[str, int]:
    """Parse ``"search_entries:10,foo:20"`` into ``{"search_entries":10,"foo":20}``.

    Empty / whitespace-only input → ``{}``. Malformed pair raises ``ValueError``
    so a misconfigured deployment fails loud at first request rather than
    silently degrading the cap.
    """
    out: dict[str, int] = {}
    if not raw or not raw.strip():
        return out
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair:
            continue
        if pair.count(":") != 1:
            raise ValueError(f"Malformed rate-limit pair {pair!r}; expected 'name:int'")
        name, limit_s = pair.split(":", 1)
        name = name.strip()
        limit_s = limit_s.strip()
        if not name:
            raise ValueError(f"Empty tool name in rate-limit pair {pair!r}")
        try:
            limit = int(limit_s)
        except ValueError as e:
            raise ValueError(f"Non-integer limit in rate-limit pair {pair!r}") from e
        out[name] = limit
    return out


# Only the public endpoints that let an unauthenticated caller create state.
OAUTH_PER_SOURCE_PER_MIN = {"/oauth/register": 10, "/oauth/authorize": 30}

_instance: RateLimiter | None = None
_oauth_instance: RateLimiter | None = None


def build_default() -> RateLimiter:
    """Construct a ``RateLimiter`` from the current process ``settings``."""
    return RateLimiter(
        global_per_min=settings.mcp_rate_limit_global_per_min,
        per_tool=_parse_per_tool_config(settings.mcp_rate_limit_per_tool),
        disabled=settings.mcp_rate_limit_disabled,
    )


def default_limiter() -> RateLimiter:
    """Lazily build (and cache) the process-wide default limiter from settings."""
    global _instance
    if _instance is None:
        _instance = build_default()
    return _instance


def oauth_limiter() -> RateLimiter:
    """Lazily build (and cache) the per-source limiter for public OAuth paths."""
    global _oauth_instance
    if _oauth_instance is None:
        _oauth_instance = RateLimiter(
            global_per_min=0,
            per_tool=OAUTH_PER_SOURCE_PER_MIN,
            disabled=settings.mcp_rate_limit_disabled,
        )
    return _oauth_instance


def reset_for_tests() -> None:
    """Drop the cached limiters so the next call re-reads settings."""
    global _instance, _oauth_instance
    _instance = None
    _oauth_instance = None
