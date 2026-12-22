from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import sentry_sdk
from lib.errors import CallerError
from mcp.server.fastmcp.exceptions import ToolError
from postgrest.exceptions import APIError

logger = logging.getLogger(__name__)
# FastMCP's root handler wraps lines at 80 columns, which splits the reference in two.
logger.propagate = False
_handler = logging.StreamHandler()
_handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
logger.addHandler(_handler)

_BAD_FORMAT = "invalid argument: dates must be real dates as YYYY-MM-DD, and ids must be UUIDs"
_BAD_LIMIT = "limit must be between 0 and 2147483647"
# Argument mistakes that only the database detects, by Postgres or PostgREST code.
# 22023 (an unknown time zone) is absent: Postgres also uses it for faults of ours,
# such as a missing role.
_ARGUMENT_ERRORS = {
    "22007": _BAD_FORMAT,
    "22008": _BAD_FORMAT,
    "22009": _BAD_FORMAT,
    "22P02": _BAD_FORMAT,
    "22P05": "text must not contain NUL characters",
    "22003": _BAD_LIMIT,
    "2201W": _BAD_LIMIT,
    "PGRST103": _BAD_LIMIT,
}


def _client_message(exc: Exception) -> str:
    """The text the MCP client, and the AI provider behind it, may see for ``exc``."""
    if isinstance(exc, CallerError):
        return str(exc)
    code = exc.code if isinstance(exc, APIError) else None
    if code in _ARGUMENT_ERRORS:
        return _ARGUMENT_ERRORS[code]
    # An integration (OpenAI's) may have reported exc already; then capture_exception
    # returns None and the event is the last one of this request.
    reference = sentry_sdk.capture_exception(exc) or sentry_sdk.last_event_id() or uuid4().hex
    # No exception message: database errors quote the rejected row.
    logger.error("tool_failed reference=%s type=%s code=%s", reference, type(exc).__name__, code)
    return f"Kindred had an internal error (reference {reference})"


def _run[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        raise ToolError(_client_message(exc)) from exc


async def _call[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    return await asyncio.to_thread(_run, fn, *args, **kwargs)
