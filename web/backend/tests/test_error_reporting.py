"""SEC-009: journal content and search text must not reach Sentry."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import sentry_sdk
from fastapi.testclient import TestClient
from lib import db, embeddings, error_reporting
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from auth import get_current_user
from main import app

# Assembled at runtime: stack frames carry source lines, so a literal would match itself.
SECRET = "-".join(["canary", "journal", "text"])


class _CapturingTransport(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[tuple[str, dict[str, Any]]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.items += [(i.type or "", json.loads(i.get_bytes())) for i in envelope.items]


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CapturingTransport]:
    transport = _CapturingTransport()
    options = error_reporting.options("https://key@o1.ingest.sentry.io/1")
    sentry_sdk.init(**{**options, "traces_sample_rate": 1.0, "transport": transport})

    def reject(request: httpx.Request) -> httpx.Response:
        row = f"row ({SECRET})"
        body = {"message": row, "code": "23502", "hint": None, "details": row}
        return httpx.Response(400, json=body)

    rejecting = httpx.Client(transport=httpx.MockTransport(reject))
    monkeypatch.setattr(db, "_http", lambda: rejecting)
    monkeypatch.setattr(db.settings, "supabase_url", "http://db.test")
    monkeypatch.setattr(embeddings, "embed", lambda text: [0.1])
    app.dependency_overrides[get_current_user] = lambda: {"user_id": "u", "jwt": "j"}
    yield transport
    app.dependency_overrides.clear()
    sentry_sdk.get_global_scope().set_client(None)


def test_failed_search_reports_the_error_without_content(sent: _CapturingTransport) -> None:
    client = TestClient(app, raise_server_exceptions=False)
    assert client.post("/search", json={"q": SECRET}).status_code == 500
    sentry_sdk.flush()

    assert SECRET not in json.dumps(sent.items)
    [error] = [item for kind, item in sent.items if kind == "event"]
    raised = error["exception"]["values"][-1]
    assert raised["type"] == "APIError"
    assert any(f["function"] == "match_entries" for f in raised["stacktrace"]["frames"])
    assert error["request"]["method"] == "POST"
    assert error["request"]["url"].endswith("/search")
    spans = [span for kind, item in sent.items if kind == "span" for span in item["items"]]
    [segment] = [span for span in spans if span["is_segment"]]
    assert segment["attributes"]["sentry.segment.name.source"]["value"] == "route"


def test_database_filters_and_logs_are_not_reported(sent: _CapturingTransport) -> None:
    with sentry_sdk.start_span(name="request"):
        logging.getLogger("kindred.test").error("saw %s", SECRET)
        try:
            db.find_pattern_by_name("u", "j", SECRET)
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
    sentry_sdk.flush()

    payload = json.dumps(sent.items)
    assert "http://db.test/rest/v1/patterns" in payload
    assert {kind for kind, _ in sent.items} >= {"event", "span"}
    assert SECRET not in payload
