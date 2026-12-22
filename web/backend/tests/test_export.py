"""GET /export against a fake Supabase that caps responses the way PostgREST does."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from lib import db
from lib.settings import settings as lib_settings

from auth import get_current_user
from main import app

USER_ID = "11111111-2222-3333-4444-555555555555"
MAX_ROWS = 100


class FakeSupabase:
    """Applies the filters, order, limit and row cap each request asks for."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.stall_after: str | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "user":
            return httpx.Response(
                200,
                json={
                    "id": USER_ID,
                    "email": "u@example.com",
                    "user_metadata": {"full_name": "U", "transcript_enabled": False},
                },
            )
        if name == "my_oauth_grants":
            return httpx.Response(200, json=[{"client_id": "c1", "client_name": "Claude"}])
        params = request.url.params
        assert params["user_id"] == f"eq.{USER_ID}"
        key = params["order"].split(".")[0]
        rows = sorted(self.tables.get(name, []), key=lambda r: r[key])
        if key in params:
            rows = [r for r in rows if r[key] > params[key].removeprefix("gt.")]
            if name == self.stall_after:
                return self._page([], len(rows))
        page = rows[: min(int(params["limit"]), MAX_ROWS)]
        if params["select"] != "*":
            page = [{c: r[c] for c in params["select"].split(",")} for r in page]
        return self._page(page, len(rows))

    @staticmethod
    def _page(rows: list[dict[str, Any]], total: int) -> httpx.Response:
        span = f"0-{len(rows) - 1}" if rows else "*"
        return httpx.Response(206, json=rows, headers={"Content-Range": f"{span}/{total}"})


@pytest.fixture
def supabase(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSupabase]:
    fake = FakeSupabase()
    http = httpx.Client(transport=httpx.MockTransport(fake))
    monkeypatch.setattr(db, "_http", lambda: http)
    monkeypatch.setattr(lib_settings, "supabase_url", "https://example.supabase.co")
    monkeypatch.setattr(lib_settings, "supabase_anon_key", "anon")
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": USER_ID,
        "jwt": "fake-jwt",
        # Older than the stored settings: claims are fixed when the token is issued.
        "user_metadata": {"transcript_enabled": True},
    }
    yield fake
    app.dependency_overrides.clear()


def _rows(count: int) -> list[dict[str, Any]]:
    # Ids run against creation order, as random uuids would.
    return [
        {"id": f"{count - i:06}", "created_at": f"2026-01-01T00:00:00.{i:06}+00:00"}
        for i in range(count)
    ]


def test_export_reads_past_the_row_cap(supabase: FakeSupabase) -> None:
    supabase.tables = {
        "entries": _rows(2 * MAX_ROWS + 1),
        "patterns": _rows(MAX_ROWS),
        "pattern_occurrences": _rows(3 * MAX_ROWS),
    }
    body = TestClient(app).get("/export").json()
    for table, rows in supabase.tables.items():
        assert body[table] == rows  # all of them, once each, oldest first


def test_export_covers_account_data_without_credentials(supabase: FakeSupabase) -> None:
    supabase.tables = {
        "connector_tokens": [
            {
                "id": "t1",
                "token": "stored-hash",
                "created_at": "2026-05-01T00:00:00Z",
                "last_used_at": None,
                "expires_at": None,
                "revoked_at": None,
            }
        ],
        "entry_embeddings": [{"entry_id": "e1", "content": "a summary", "embedding": "[0.1]"}],
    }
    res = TestClient(app).get("/export")
    body = res.json()
    assert body["user_id"] == USER_ID
    assert body["profile"]["email"] == "u@example.com"
    assert body["settings"]["transcript_enabled"] is False
    assert body["connector_tokens"][0]["id"] == "t1"
    assert body["search_texts"] == [{"entry_id": "e1", "content": "a summary"}]
    assert body["oauth_grants"] == [{"client_id": "c1", "client_name": "Claude"}]
    assert "stored-hash" not in res.text


def test_export_fails_rather_than_return_part_of_the_data(supabase: FakeSupabase) -> None:
    supabase.tables = {"entries": _rows(MAX_ROWS + 1)}
    supabase.stall_after = "entries"
    res = TestClient(app, raise_server_exceptions=False).get("/export")
    assert res.status_code == 500
