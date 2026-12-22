"""SEC-020: what an MCP client is told when a tool fails."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import sentry_sdk
from lib import db, embeddings, error_reporting
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent
from openai import OpenAI
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from auth import current_user_id
from tools import entries as entry_tools

# Assembled at runtime: stack frames carry source lines, so a literal would match itself.
SECRET = "-".join(["canary", "internal", "text"])


class _CapturingTransport(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.events += [json.loads(i.get_bytes()) for i in envelope.items if i.type == "event"]


@pytest.fixture
def sent() -> Iterator[_CapturingTransport]:
    transport = _CapturingTransport()
    options = error_reporting.options("https://key@o1.ingest.sentry.io/1")
    sentry_sdk.init(**{**options, "transport": transport})
    yield transport
    sentry_sdk.get_global_scope().set_client(None)


def _database_answers(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    body = {"message": SECRET, "code": code, "hint": SECRET, "details": SECRET}
    rejecting = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(400, json=body))
    )
    monkeypatch.setattr(db, "_http", lambda: rejecting)
    monkeypatch.setattr(db.settings, "supabase_url", "http://db.test")
    monkeypatch.setattr(db.settings, "supabase_jwt_secret", "s" * 32)


async def _error_text(tool: str, arguments: dict[str, Any]) -> str:
    server = FastMCP("test")
    server.add_tool(getattr(entry_tools, tool))
    token = current_user_id.set("00000000-1111-2222-3333-444444444444")
    try:
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(tool, arguments)
    finally:
        current_user_id.reset(token)
    assert result.isError
    [content] = result.content
    assert isinstance(content, TextContent)
    return content.text


async def test_database_failure_is_hidden_and_traceable(
    monkeypatch: pytest.MonkeyPatch, sent: _CapturingTransport, caplog: pytest.LogCaptureFixture
) -> None:
    _database_answers(monkeypatch, "23502")
    with caplog.at_level(logging.ERROR, logger="tools"):
        text = await _error_text("get_entry", {"date": "2026-05-01"})
    sentry_sdk.flush()

    [event] = sent.events
    assert SECRET not in text + caplog.text
    assert event["event_id"] in text
    assert event["event_id"] in caplog.text
    assert "code=23502" in caplog.text


async def test_embedding_failure_reference_matches_the_only_event(
    monkeypatch: pytest.MonkeyPatch, sent: _CapturingTransport
) -> None:
    client = OpenAI(
        api_key="k",
        base_url="http://embeddings.test",
        max_retries=0,
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(401, json={"error": {"message": SECRET}})
            )
        ),
    )
    monkeypatch.setattr(embeddings, "_client", lambda: client)
    text = await _error_text("search_entries", {"query": "loneliness"})
    sentry_sdk.flush()

    [event] = sent.events
    assert SECRET not in text
    assert event["event_id"] in text


async def test_unexpected_value_error_is_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: Any) -> None:
        raise ValueError(SECRET)

    monkeypatch.setattr(db, "get_entry_by_date", fail)
    text = await _error_text("get_entry", {"date": "2026-05-01"})
    assert SECRET not in text
    assert "reference" in text


async def test_correctable_mistakes_stay_readable(
    monkeypatch: pytest.MonkeyPatch, sent: _CapturingTransport
) -> None:
    assert "provide exactly one of" in await _error_text("get_entry", {})
    _database_answers(monkeypatch, "22007")
    text = await _error_text("get_entry", {"date": "yesterday"})
    sentry_sdk.flush()

    assert "YYYY-MM-DD" in text
    assert SECRET not in text
    assert sent.events == []
