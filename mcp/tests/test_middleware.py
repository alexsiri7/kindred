"""Unit tests for mcp/middleware.py (no ``main`` import required)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from lib.rate_limit import RateLimiter

import middleware
import settings as settings_module
from auth import current_user_id
from middleware import (
    _source_key,
    bearer_token,
    buffer_body,
    resolve_bearer,
    tool_name_from_body,
    with_rate_limit,
    with_user_context,
)

# ---------------------------------------------------------------------------
# tool_name_from_body (pure, no ASGI app)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_entry"}}
            ).encode(),
            "get_entry",
        ),
        (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
            None,
        ),
        (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode(),
            None,
        ),
        (b"", None),
        (b"not-json", None),
        (b"\xff\xfe", None),
        (b'["not", "a", "dict"]', None),
        (b'{"method":"tools/call","params":"not-a-dict"}', None),
        (b'{"method":"tools/call","params":{"name":123}}', None),
    ],
)
def test_tool_name_from_body(body: bytes, expected: str | None) -> None:
    assert tool_name_from_body(body) == expected


# ---------------------------------------------------------------------------
# _source_key (pure, no ASGI app)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ({"client": ("198.51.100.4", 12345), "headers": []}, "198.51.100.4"),
        (
            {
                "client": ("10.0.0.1", 12345),
                "headers": [(b"x-real-ip", b" 203.0.113.9 ")],
            },
            "203.0.113.9",
        ),
        (
            {
                "client": ("10.0.0.1", 12345),
                "headers": [(b"X-Real-IP", b"2001:db8:0:1::abcd")],
            },
            "2001:db8:0:1::/64",
        ),
        (
            {
                "client": ("::ffff:203.0.113.7", 12345),
                "headers": [],
            },
            "203.0.113.7",
        ),
        ({"client": ("not-an-ip", 12345), "headers": []}, "unknown"),
        ({"headers": []}, "unknown"),
    ],
)
def test_source_key(scope: dict[str, Any], expected: str) -> None:
    assert _source_key(scope) == expected


# ---------------------------------------------------------------------------
# bearer_token + resolve_bearer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([(b"authorization", b"Bearer tok-123")], "tok-123"),
        ([(b"Authorization", b"bearer  tok-456 ")], "tok-456"),
        ([(b"authorization", b"Basic abc")], None),
        ([(b"authorization", b"Bearer   ")], None),
        ([], None),
    ],
)
def test_bearer_token(headers: list[tuple[bytes, bytes]], expected: str | None) -> None:
    assert bearer_token(headers) == expected


@pytest.mark.asyncio
async def test_resolve_bearer_tries_jwt_before_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_jwt(token: str) -> str | None:
        calls.append(f"jwt:{token}")
        return "jwt-user"

    async def fake_connector(token: str) -> str | None:
        calls.append(f"connector:{token}")
        return "connector-user"

    monkeypatch.setattr(middleware, "resolve_user_id_from_jwt", fake_jwt)
    monkeypatch.setattr(middleware, "resolve_user_id", fake_connector)

    assert await resolve_bearer("eyJabc") == "jwt-user"
    assert calls == ["jwt:eyJabc"]


@pytest.mark.asyncio
async def test_resolve_bearer_falls_back_to_connector_when_jwt_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_jwt(token: str) -> str | None:
        calls.append(f"jwt:{token}")
        return None

    async def fake_connector(token: str) -> str | None:
        calls.append(f"connector:{token}")
        return "connector-user"

    monkeypatch.setattr(middleware, "resolve_user_id_from_jwt", fake_jwt)
    monkeypatch.setattr(middleware, "resolve_user_id", fake_connector)

    assert await resolve_bearer("eyJabc") == "connector-user"
    assert calls == ["jwt:eyJabc", "connector:eyJabc"]

    calls.clear()
    assert await resolve_bearer("opaque-token") == "connector-user"
    assert calls == ["connector:opaque-token"]


# ---------------------------------------------------------------------------
# buffer_body + trailing disconnect replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_buffer_body_replays_chunks_and_trailing_disconnect() -> None:
    events: list[dict[str, Any]] = [
        {"type": "http.request", "body": b'{"method":', "more_body": True},
        {"type": "http.request", "body": b'"tools/list"}', "more_body": True},
        {"type": "http.disconnect"},
        {"type": "http.disconnect"},
    ]

    async def receive() -> dict[str, Any]:
        return events.pop(0)

    body, replay_receive = await buffer_body(receive)
    assert body == b'{"method":"tools/list"}'

    assert await replay_receive() == {
        "type": "http.request",
        "body": body,
        "more_body": False,
    }
    assert await replay_receive() == {"type": "http.disconnect"}
    assert await replay_receive() == {"type": "http.disconnect"}


# ---------------------------------------------------------------------------
# Kill switch skips body buffering & 401 precedes 429
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_kill_switch_skips_body_buffering() -> None:
    receive_calls = 0

    async def original_receive() -> dict[str, Any]:
        nonlocal receive_calls
        receive_calls += 1
        return {"type": "http.request", "body": b"raw", "more_body": False}

    seen_receive: list[Any] = []

    async def inner_app(scope: Any, receive: Any, send: Any) -> None:
        seen_receive.append(receive)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    limiter = RateLimiter(global_per_min=1, per_tool={}, disabled=True)
    app = with_rate_limit(inner_app, limiter=limiter)

    sent: list[dict[str, Any]] = []

    async def fake_send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    token = current_user_id.set("user-1")
    try:
        await app({"type": "http", "path": "/mcp/", "headers": []}, original_receive, fake_send)
    finally:
        current_user_id.reset(token)

    assert receive_calls == 0
    assert seen_receive == [original_receive]
    assert sent[0]["status"] == 200


@pytest.mark.asyncio
async def test_401_takes_precedence_over_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module.settings, "mcp_base_url", "https://test.example.com")

    async def reject(_token: str) -> str | None:
        return None

    monkeypatch.setattr(middleware, "resolve_user_id", reject)
    monkeypatch.setattr(middleware, "resolve_user_id_from_jwt", lambda _t: None)

    inner_called = False

    async def inner_app(scope: Any, receive: Any, send: Any) -> None:
        nonlocal inner_called
        inner_called = True

    limiter = RateLimiter(global_per_min=1, per_tool={}, disabled=False)
    app = with_user_context(with_rate_limit(inner_app, limiter=limiter))

    async def fake_receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    statuses: list[int] = []
    for _ in range(3):
        sent: list[dict[str, Any]] = []

        async def fake_send(msg: dict[str, Any], _sent: list[dict[str, Any]] = sent) -> None:
            _sent.append(msg)

        await app(
            {"type": "http", "path": "/mcp/", "headers": [(b"authorization", b"Bearer bad")]},
            fake_receive,
            fake_send,
        )
        statuses.append(sent[0]["status"])
        assert [b"content-type", b"application/json"] == sent[0]["headers"][0]
        assert sent[0]["headers"][1][0] == b"www-authenticate"
        assert sent[1]["body"] == b'{"error":"unauthorized"}'

    assert statuses == [401, 401, 401]
    assert not inner_called


@pytest.mark.asyncio
async def test_healthz_and_public_paths() -> None:
    called_paths: list[str] = []

    async def inner_app(scope: Any, receive: Any, send: Any) -> None:
        called_paths.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"inner"})

    app = with_user_context(inner_app)

    async def fake_receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    health_sent: list[dict[str, Any]] = []
    await app(
        {"type": "http", "path": "/healthz", "headers": []},
        fake_receive,
        lambda msg: _append(health_sent, msg),
    )
    assert health_sent[0]["status"] == 200
    assert health_sent[0]["headers"] == [[b"content-type", b"application/json"]]
    assert health_sent[1]["body"] == b'{"ok":true}'
    assert called_paths == []

    public_sent: list[dict[str, Any]] = []
    await app(
        {"type": "http", "path": "/.well-known/oauth-protected-resource", "headers": []},
        fake_receive,
        lambda msg: _append(public_sent, msg),
    )
    assert called_paths == ["/.well-known/oauth-protected-resource"]


async def _append(target: list[dict[str, Any]], msg: dict[str, Any]) -> None:
    target.append(msg)
