"""Sentry setup shared by both backends.

The privacy page promises that Sentry receives "only error stack traces and
request metadata", never journal content. So everything sent is built from an
allowlist here: a field nobody listed is dropped. Exception messages are
dropped too, because database and validation errors quote the values they
rejected.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

import sentry_sdk
from sentry_sdk.types import Event, Hint

_EVENT_KEYS = (
    "event_id", "timestamp", "platform", "level", "environment", "release",
    "server_name", "sdk", "modules", "transaction", "transaction_info",
)
_MECHANISM_KEYS = ("type", "handled", "exception_id", "parent_id", "is_exception_group")
_FRAME_KEYS = (
    "filename", "abs_path", "function", "module", "lineno", "in_app",
    "pre_context", "context_line", "post_context",
)
_TRACE_KEYS = ("trace_id", "span_id", "parent_span_id", "op", "status")
_SPAN_ATTRIBUTES = (
    "sentry.op", "sentry.origin", "sentry.span.source", "sentry.segment.id",
    "sentry.segment.name", "sentry.environment", "sentry.release",
    "sentry.sdk.name", "sentry.sdk.version", "http.request.method",
    "http.response.status_code", "http.route", "url.path", "url.full",
    "gen_ai.operation.name", "gen_ai.request.model",
    "gen_ai.usage.input_tokens", "gen_ai.usage.total_tokens",
)


def _pick(source: Mapping[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    return {key: source[key] for key in keys if key in source}


def _without_query(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _pick_with_url(source: Mapping[str, Any], keys: Iterable[str], url_key: str) -> dict[str, Any]:
    picked = _pick(source, keys)
    if url_key in picked:
        picked[url_key] = _without_query(str(picked[url_key]))
    return picked


def _values(container: Any) -> list[dict[str, Any]]:
    return (container or {}).get("values") or []


def _exception(source: dict[str, Any]) -> dict[str, Any]:
    scrubbed = _pick(source, ("type", "module", "thread_id"))
    if source.get("mechanism"):
        scrubbed["mechanism"] = _pick(source["mechanism"], _MECHANISM_KEYS)
    if source.get("stacktrace"):
        frames = source["stacktrace"].get("frames") or []
        scrubbed["stacktrace"] = {"frames": [_pick(frame, _FRAME_KEYS) for frame in frames]}
    return scrubbed


def _http_breadcrumb(source: dict[str, Any]) -> dict[str, Any]:
    return {
        **_pick(source, ("type", "category", "level", "timestamp")),
        "data": _pick_with_url(
            source.get("data") or {},
            ("url", "http.request.method", "http.method", "http.response.status_code"),
            "url",
        ),
    }


def scrub_event(event: Event, hint: Hint) -> Event | None:
    """``before_send``: rebuild an error event from the allowlist."""
    source = cast(dict[str, Any], event)
    scrubbed = _pick(source, _EVENT_KEYS)
    scrubbed["exception"] = {"values": [_exception(e) for e in _values(source.get("exception"))]}
    scrubbed["breadcrumbs"] = {
        "values": [
            _http_breadcrumb(crumb)
            for crumb in _values(source.get("breadcrumbs"))
            if crumb.get("category") == "httplib"
        ]
    }
    if source.get("request"):
        scrubbed["request"] = _pick_with_url(source["request"], ("method", "url"), "url")
    contexts = source.get("contexts") or {}
    scrubbed["contexts"] = {
        "runtime": _pick(contexts.get("runtime") or {}, ("name", "version")),
        "trace": _pick(contexts.get("trace") or {}, _TRACE_KEYS),
    }
    return cast(Event, scrubbed)


def scrub_span(span: Any, hint: Hint) -> Any:
    """``before_send_span``: keep only allowlisted attributes.

    The SDK sends the original span if this raises, so ``options`` also turns
    collection off at the source.
    """
    attributes = _pick_with_url(span.get("attributes") or {}, _SPAN_ATTRIBUTES, "url.full")
    return {**span, "attributes": attributes}


def options(dsn: str) -> dict[str, Any]:
    """Client options for ``sentry_sdk.init``.

    Do not add ``LoggingIntegration``: it forwards log records, which are
    neither stack traces nor request metadata and never pass ``scrub_event``.
    """
    off = {"mode": "off"}
    return {
        "dsn": dsn,
        "traces_sample_rate": 0.1,
        "environment": "production",
        "data_collection": {
            "user_info": False,
            "cookies": off,
            "http_headers": {"request": off},
            "http_bodies": [],
            "url_query_params": off,
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
            "database_query_data": False,
            "queues": False,
            "stack_frame_variables": False,
        },
        "max_request_body_size": "never",
        "before_send": scrub_event,
        "before_send_span": scrub_span,
    }


def init_error_reporting(dsn: str) -> None:
    if dsn:
        sentry_sdk.init(**options(dsn))
