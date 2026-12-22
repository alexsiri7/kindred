"""SEC-020: what an MCP client is told when a tool fails."""

from __future__ import annotations

import io
import json
import re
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

import audit
from auth import current_user_id
from tools import entries as entry_tools
from tools import patterns as pattern_tools

# Assembled at runtime: stack frames carry source lines, so a literal would match itself.
SECRET = "-".join(["canary", "internal", "text"])
USER_ID = "00000000-1111-2222-3333-444444444444"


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


@pytest.fixture
def log_output(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    """What the server's own handler writes; caplog would miss a handler that splits lines."""
    output = io.StringIO()
    monkeypatch.setattr(audit.logger.handlers[0], "stream", output)
    return output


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
    server.add_tool(getattr(entry_tools, tool, None) or getattr(pattern_tools, tool))
    token = current_user_id.set(USER_ID)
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
    monkeypatch: pytest.MonkeyPatch, sent: _CapturingTransport, log_output: io.StringIO
) -> None:
    _database_answers(monkeypatch, "23502")
    text = await _error_text("get_entry", {"date": "2026-05-01"})
    sentry_sdk.flush()

    [event] = sent.events
    [line] = log_output.getvalue().splitlines()
    assert SECRET not in text + line
    assert event["event_id"] in text
    assert event["event_id"] in line
    assert "23502" in line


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


async def test_unexpected_value_error_is_hidden_and_traceable_without_sentry(
    monkeypatch: pytest.MonkeyPatch, log_output: io.StringIO
) -> None:
    def fail(*args: Any) -> None:
        raise ValueError(SECRET)

    monkeypatch.setattr(db, "get_entry_by_date", fail)
    text = await _error_text("get_entry", {"date": "2026-05-01"})
    [reference] = re.findall(r"[0-9a-f]{32}", text)
    [line] = log_output.getvalue().splitlines()
    assert SECRET not in text + line
    assert reference in line


async def test_correctable_mistakes_stay_readable(
    monkeypatch: pytest.MonkeyPatch, sent: _CapturingTransport
) -> None:
    assert "provide exactly one of" in await _error_text("get_entry", {})
    monkeypatch.setattr(db, "get_entry_by_date", lambda *args: None)
    assert "entry not found" in await _error_text("get_entry", {"date": "2026-05-01"})
    assert "between 0 and 50" in await _error_text("list_recent_entries", {"limit": 51})
    sentry_sdk.flush()

    assert sent.events == []


@pytest.mark.parametrize(
    ("code", "tool", "arguments", "hint"),
    [
        ("22007", "get_entry", {"date": "last tuesday"}, "YYYY-MM-DD"),
        ("22009", "list_patterns", {"active_since": "2026-01-01T00:00:00+99:00"}, "YYYY-MM-DD"),
        ("22P05", "update_entry", {"id": USER_ID, "mood": "\x00"}, "NUL"),
    ],
)
async def test_mistakes_only_the_database_detects_stay_readable(
    monkeypatch: pytest.MonkeyPatch,
    sent: _CapturingTransport,
    code: str,
    tool: str,
    arguments: dict[str, Any],
    hint: str,
) -> None:
    _database_answers(monkeypatch, code)
    text = await _error_text(tool, arguments)
    sentry_sdk.flush()

    assert hint in text
    assert SECRET not in text
    assert sent.events == []
