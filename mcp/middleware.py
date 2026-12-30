"""ASGI middleware for bearer authentication and rate limiting."""

from __future__ import annotations

import ipaddress
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, MutableMapping, Sequence
from typing import Any

from lib.rate_limit import RateLimitDecision, RateLimiter

import rate_limit
from auth import current_user_id, resolve_user_id, resolve_user_id_from_jwt
from settings import settings

logger = logging.getLogger(__name__)

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

_PUBLIC_PATH_PREFIXES = ("/.well-known/", "/oauth/")


def _is_public_path(path: str) -> bool:
    return path.startswith(_PUBLIC_PATH_PREFIXES)


async def _send_json(
    send: Send,
    status: int,
    body: bytes,
    extra_headers: list[list[bytes]] | None = None,
) -> None:
    headers: list[list[bytes]] = [[b"content-type", b"application/json"]]
    if extra_headers:
        headers.extend(extra_headers)
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": headers,
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _send_401(send: Send) -> None:
    base = settings.mcp_base_url.rstrip("/") if settings.mcp_base_url else ""
    resource_metadata_url = f"{base}/.well-known/oauth-protected-resource"
    www_auth = f'Bearer realm="kindred", resource_metadata="{resource_metadata_url}"'
    await _send_json(
        send,
        401,
        b'{"error":"unauthorized"}',
        extra_headers=[[b"www-authenticate", www_auth.encode("ascii")]],
    )


async def _send_429(send: Send, decision: RateLimitDecision) -> None:
    retry_after = decision.retry_after_seconds
    await _send_json(
        send,
        429,
        f'{{"error":"rate_limited","retry_after":{retry_after}}}'.encode(),
        extra_headers=[[b"retry-after", str(retry_after).encode("ascii")]],
    )


def bearer_token(headers: Iterable[Sequence[bytes]]) -> str | None:
    """Extract the Bearer credential from raw ASGI header pairs, or ``None``."""
    auth = ""
    for name, value in headers:
        if name.lower() == b"authorization":
            auth = value.decode("latin-1")
    if not auth.lower().startswith("bearer "):
        return None
    return auth.split(" ", 1)[1].strip() or None


async def resolve_bearer(token: str) -> str | None:
    """Resolve a bearer token to a ``user_id``, trying JWT before connector lookup."""
    if not token:
        return None
    # JWTs always start with "eyJ" (base64 of '{"...'); try JWT first,
    # then fall through to the connector-token DB lookup.
    if token.startswith("eyJ"):
        user_id = resolve_user_id_from_jwt(token)
        if user_id is not None:
            return user_id
    return await resolve_user_id(token)


def with_user_context(app: ASGIApp) -> ASGIApp:
    """ASGI middleware: authenticate bearer tokens and populate ``current_user_id``."""

    async def wrapper(scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path == "/healthz":
            await _send_json(send, 200, b'{"ok":true}')
            return
        if _is_public_path(path):
            # OAuth + discovery endpoints are intentionally unauthenticated;
            # let FastMCP's custom_route handlers serve them.
            await app(scope, receive, send)
            return

        token = bearer_token(scope.get("headers", []))
        user_id = await resolve_bearer(token) if token else None
        if user_id is not None:
            ctx_token = current_user_id.set(user_id)
            try:
                await app(scope, receive, send)
            finally:
                current_user_id.reset(ctx_token)
            return

        # Unauthenticated request to a protected path → 401 with the
        # RFC 9728 resource_metadata pointer so MCP clients can discover
        # the OAuth flow (public OAuth/discovery routes already passed through above).
        await _send_401(send)

    return wrapper


def _source_key(scope: Scope) -> str:
    """Address an unauthenticated request is limited by.

    Railway's edge puts the client address in X-Real-IP; its staff say a value
    sent by the caller is overwritten, but the docs do not promise it. The
    socket peer is the edge itself. IPv6 is grouped per /64, which one
    subscriber usually controls whole.
    """
    peer = scope.get("client")
    raw = peer[0] if peer else ""
    for name, value in scope.get("headers", []):
        if name.lower() == b"x-real-ip":
            raw = value.decode("latin-1").strip()
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return "unknown"
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is None:
            return str(ipaddress.IPv6Network((int(ip), 64), strict=False))
        ip = ip.ipv4_mapped
    return str(ip)


def tool_name_from_body(body: bytes) -> str | None:
    """Return the JSON-RPC ``tools/call`` tool name from a request body, or ``None``."""
    if not body:
        return None
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        logger.debug("rate_limit: body parse failed; per-tool cap will not apply")
        return None
    if not isinstance(parsed, dict) or parsed.get("method") != "tools/call":
        return None
    params = parsed.get("params")
    if not isinstance(params, dict):
        return None
    name = params.get("name")
    return name if isinstance(name, str) else None


def _replay_receive(
    body: bytes,
    trailing: MutableMapping[str, Any] | None,
    original_receive: Receive,
) -> Receive:
    """Build a ``receive`` callable that replays ``body``, any trailing event, then delegates."""
    replayed = False
    pending_trailing = trailing

    async def receive() -> MutableMapping[str, Any]:
        nonlocal replayed, pending_trailing
        if not replayed:
            replayed = True
            return {
                "type": "http.request",
                "body": body,
                "more_body": False,
            }
        if pending_trailing is not None:
            msg = pending_trailing
            pending_trailing = None
            return msg
        return await original_receive()

    return receive


async def buffer_body(receive: Receive) -> tuple[bytes, Receive]:
    """Read all ``http.request`` chunks from ``receive`` and return ``(body, replay_receive)``."""
    body_chunks: list[bytes] = []
    trailing: MutableMapping[str, Any] | None = None
    more_body = True
    while more_body:
        message = await receive()
        if message.get("type") == "http.request":
            chunk = message.get("body", b"")
            if chunk:
                body_chunks.append(chunk)
            more_body = bool(message.get("more_body", False))
        else:
            # Disconnect or unexpected message — remember it so the
            # inner app sees it on the next receive() (e.g. a slow
            # tool body that polls request.is_disconnected()).
            trailing = message
            more_body = False
    body = b"".join(body_chunks)
    return body, _replay_receive(body, trailing, receive)


def with_rate_limit(app: ASGIApp, limiter: RateLimiter | None = None) -> ASGIApp:
    """ASGI middleware: enforce per-user rate limits on /mcp/ tool calls (#42)
    and per-source limits on /oauth/register and /oauth/authorize (#149).

    Composes inside ``with_user_context`` so the resolved ``current_user_id``
    is available. The other public paths (``/healthz``, ``/.well-known/...``,
    ``/oauth/...``) and unauthenticated requests pass through — the upstream
    401 handler runs before us, so a request that would 401 must not 429.
    ``limiter`` replaces the per-user limiter only.

    Body buffering is required because all MCP traffic flows through one
    endpoint and we need ``params.name`` for per-tool buckets. We replay the
    buffered body to the inner app so FastMCP sees an unmodified request.
    """

    async def wrapper(scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path in rate_limit.OAUTH_PER_SOURCE_PER_MIN:
            decision = rate_limit.oauth_limiter().check(_source_key(scope), path)
            if not decision.allowed:
                logger.info(
                    "rate_limited oauth path=%s retry_after=%d",
                    path,
                    decision.retry_after_seconds,
                )
                await _send_429(send, decision)
                return
        if _is_public_path(path):
            await app(scope, receive, send)
            return

        user_id = current_user_id.get(None)
        if user_id is None:
            # Defensive: with the standard middleware order
            # (with_user_context outer), unauthenticated requests are
            # 401'd upstream and never reach here. This guards against
            # direct mounts or reordering — auth must always win over 429.
            await app(scope, receive, send)
            return

        active_limiter = limiter if limiter is not None else rate_limit.default_limiter()
        if active_limiter.is_disabled:
            # Kill-switch true bypass: skip body buffering entirely so the
            # incident-response switch removes the middleware from the path.
            await app(scope, receive, send)
            return

        body_bytes, replay_receive = await buffer_body(receive)
        tool_name = tool_name_from_body(body_bytes)
        decision = active_limiter.check(user_id=user_id, tool_name=tool_name)

        if not decision.allowed:
            # Single-line INFO log for ops visibility — never log the body.
            logger.info(
                "rate_limited user=%s bucket=%s retry_after=%d",
                user_id[:8],
                tool_name or "global",
                decision.retry_after_seconds,
            )
            await _send_429(send, decision)
            return

        await app(scope, replay_receive, send)

    return wrapper
