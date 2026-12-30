"""Smoke tests for each router with auth + supabase clients overridden."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from lib import db, embeddings
from lib.rate_limit import RateLimiter

from auth import get_current_user
from main import app
from routes import search as search_route

USER_ID = "11111111-2222-3333-4444-555555555555"
USER = {
    "user_id": USER_ID,
    "email": "u@example.com",
    "jwt": "fake-jwt",
}


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[get_current_user] = lambda: USER
    yield TestClient(app)
    app.dependency_overrides.clear()


def _stub_table(rows: list[dict[str, Any]]) -> MagicMock:
    """Build a chainable Supabase query stub that always resolves to ``rows``."""
    stub = MagicMock()
    response = MagicMock()
    response.data = rows
    # Every chained method returns the same stub; .execute() yields the response.
    stub.select.return_value = stub
    stub.insert.return_value = stub
    stub.update.return_value = stub
    stub.eq.return_value = stub
    stub.order.return_value = stub
    stub.limit.return_value = stub
    stub.gte.return_value = stub
    stub.in_.return_value = stub
    stub.execute.return_value = response
    return stub


def _stub_supabase(table_rows: dict[str, list[dict[str, Any]]]) -> MagicMock:
    sb = MagicMock()
    sb.table = lambda name: _stub_table(table_rows.get(name, []))
    rpc_response = MagicMock()
    rpc_response.data = table_rows.get("__rpc__", [])
    sb.rpc.return_value.execute.return_value = rpc_response
    return sb


def test_list_entries(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    rows = [{"id": "e1", "date": "2026-05-01", "summary": "ok", "mood": None}]
    monkeypatch.setattr(
        db, "user_client", lambda _uid, _jwt=None: _stub_supabase({"entries": rows})
    )
    res = client.get("/entries")
    assert res.status_code == 200
    assert res.json()[0]["id"] == "e1"


def test_get_entry_returns_404(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    monkeypatch.setattr(
        db, "user_client", lambda _uid, _jwt=None: _stub_supabase({"entries": []})
    )
    res = client.get("/entries/aaaa1111-bbbb-2222-cccc-333333333333")
    assert res.status_code == 404


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/entries/not-a-uuid"),
        ("DELETE", "/entries/not-a-uuid"),
        ("GET", "/patterns/not-a-uuid"),
        ("POST", "/connect/tokens/not-a-uuid/revoke"),
    ],
)
def test_malformed_id_is_rejected_before_the_database(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, method: str, path: str
) -> None:
    user_client = MagicMock()
    monkeypatch.setattr(db, "user_client", user_client)
    res = client.request(method, path)
    assert res.status_code == 422
    user_client.assert_not_called()


def test_list_patterns(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    rows = [{"id": "p1", "name": "Sunday dread"}]
    monkeypatch.setattr(
        db, "user_client", lambda _uid, _jwt=None: _stub_supabase({"patterns": rows})
    )
    res = client.get("/patterns")
    assert res.status_code == 200
    assert res.json()[0]["name"] == "Sunday dread"


def test_search_rejects_empty(client: TestClient) -> None:
    res = client.post("/search", json={"q": "   "})
    assert res.status_code == 400


def test_search_returns_matches(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    monkeypatch.setattr(embeddings, "embed", lambda _t: [0.1, 0.2, 0.3])
    matches = [{"entry_id": "e1", "similarity": 0.9, "content": "x"}]
    monkeypatch.setattr(
        db,
        "user_client",
        lambda _uid, _jwt=None: _stub_supabase({"__rpc__": matches}),
    )
    res = client.post("/search", json={"q": "loneliness"})
    assert res.status_code == 200
    assert res.json()[0]["entry_id"] == "e1"


def test_out_of_bounds_requests_are_rejected(client: TestClient) -> None:
    listing = client.get("/entries", params={"limit": 51})
    assert listing.status_code == 400
    assert "between 0 and 50" in listing.json()["detail"]

    text = "private words " * 200
    search = client.post("/search", json={"q": text})
    assert search.status_code == 400
    assert "private words" not in search.text


def test_search_is_rate_limited_per_user(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    embedded: list[str] = []

    def embed(text: str) -> list[float]:
        embedded.append(text)
        return [0.1]

    monkeypatch.setattr(embeddings, "embed", embed)
    monkeypatch.setattr(db, "user_client", lambda _uid, _jwt=None: _stub_supabase({}))
    allowed = search_route.SEARCHES_PER_MIN
    monkeypatch.setattr(
        search_route,
        "_limiter",
        RateLimiter(global_per_min=allowed, per_tool={}, disabled=False),
    )

    for _ in range(allowed):
        assert client.post("/search", json={"q": "loneliness"}).status_code == 200
    denied = client.post("/search", json={"q": "loneliness"})
    assert denied.status_code == 429
    assert 1 <= int(denied.headers["Retry-After"]) <= 60
    assert len(embedded) == allowed

    app.dependency_overrides[get_current_user] = lambda: {**USER, "user_id": "another-user"}
    assert client.post("/search", json={"q": "loneliness"}).status_code == 200


def test_settings_patch_accepts_crisis_ack(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    captured: dict[str, Any] = {}

    def _fake_update(_uid: str, _jwt: str, patch: dict[str, Any]) -> dict[str, Any]:
        captured["patch"] = patch
        return patch

    monkeypatch.setattr(db, "update_my_settings", _fake_update)

    res = client.patch(
        "/settings",
        json={"crisis_disclaimer_acknowledged_at": "2026-05-03T12:00:00Z"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["crisis_disclaimer_acknowledged_at"] == "2026-05-03T12:00:00Z"
    assert captured["patch"] == {
        "crisis_disclaimer_acknowledged_at": "2026-05-03T12:00:00Z"
    }


def test_mint_connector_token(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    inserted: dict[str, Any] = {}

    def _build_user_client(_uid: str, _jwt: str | None = None) -> MagicMock:
        sb = MagicMock()

        def _table(name: str) -> MagicMock:
            t = MagicMock()
            response = MagicMock()
            response.data = [{"created_at": "2026-05-01T00:00:00Z"}]

            def _insert(payload: dict[str, Any]) -> MagicMock:
                inserted["payload"] = payload
                exec_mock = MagicMock()
                exec_mock.execute.return_value = response
                return exec_mock

            t.insert.side_effect = _insert
            return t

        sb.table.side_effect = _table
        return sb

    monkeypatch.setattr(db, "user_client", _build_user_client)
    res = client.post("/connect/token")
    assert res.status_code == 200
    body = res.json()
    assert isinstance(body["token"], str) and len(body["token"]) > 20
    assert inserted["payload"]["user_id"] == USER_ID


# ---------------------------------------------------------------------------
# settings + account
# ---------------------------------------------------------------------------
def _use_token_issued_with(metadata: dict[str, Any]) -> None:
    app.dependency_overrides[get_current_user] = lambda: {**USER, "user_metadata": metadata}


def test_get_settings_reads_stored_settings_not_token_claims(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    _use_token_issued_with({"timezone": "Europe/London", "transcript_enabled": True})
    stored = {"timezone": "America/New_York", "transcript_enabled": False}
    monkeypatch.setattr(db, "get_auth_user", lambda _jwt: {"user_metadata": stored})
    res = client.get("/settings")
    assert res.status_code == 200
    assert res.json() == {
        "timezone": "America/New_York",
        "transcript_enabled": False,
        "crisis_disclaimer_acknowledged_at": None,
    }


def test_get_settings_defaults_when_metadata_empty(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setattr(db, "get_auth_user", lambda _jwt: {"user_metadata": {}})
    res = client.get("/settings")
    assert res.status_code == 200
    assert res.json() == {
        "timezone": None,
        "transcript_enabled": True,
        "crisis_disclaimer_acknowledged_at": None,
    }


def test_patch_settings_writes_only_the_supplied_setting(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """A token issued before transcripts were turned off must not turn them on again."""
    _use_token_issued_with({"transcript_enabled": True})
    captured: dict[str, Any] = {}

    def _fake_update(user_id: str, jwt: str, patch: dict[str, Any]) -> dict[str, Any]:
        captured.update(user_id=user_id, jwt=jwt, patch=patch)
        return {"transcript_enabled": False, **patch}

    monkeypatch.setattr(db, "update_my_settings", _fake_update)
    res = client.patch("/settings", json={"timezone": "Europe/London"})
    assert res.status_code == 200
    assert captured == {
        "user_id": USER_ID,
        "jwt": "fake-jwt",
        "patch": {"timezone": "Europe/London"},
    }
    assert res.json() == {
        "timezone": "Europe/London",
        "transcript_enabled": False,
        "crisis_disclaimer_acknowledged_at": None,
    }


def test_list_connector_tokens(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    rows = [
        {
            "id": "aaaa1111-bbbb-2222-cccc-333333333333",
            "created_at": "2026-05-01T00:00:00Z",
            "last_used_at": None,
            "expires_at": "2026-07-30T00:00:00Z",
            "revoked_at": None,
        }
    ]
    monkeypatch.setattr(
        db,
        "user_client",
        lambda _uid, _jwt=None: _stub_supabase({"connector_tokens": rows}),
    )
    res = client.get("/connect/tokens")
    assert res.status_code == 200
    body = res.json()
    assert isinstance(body, list)
    assert body[0]["id"] == rows[0]["id"]
    assert body[0]["expires_at"] == rows[0]["expires_at"]


def test_revoke_connector_token(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    token_id = "aaaa1111-bbbb-2222-cccc-333333333333"
    updated = {"id": token_id, "revoked_at": "2026-05-04T12:00:00Z"}
    monkeypatch.setattr(
        db,
        "user_client",
        lambda _uid, _jwt=None: _stub_supabase({"connector_tokens": [updated]}),
    )
    res = client.post(f"/connect/tokens/{token_id}/revoke")
    assert res.status_code == 200
    body = res.json()
    assert body["id"] == token_id
    assert body["revoked_at"] == "2026-05-04T12:00:00Z"


def test_revoke_connector_token_not_found(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setattr(
        db,
        "user_client",
        lambda _uid, _jwt=None: _stub_supabase({"connector_tokens": []}),
    )
    res = client.post(
        "/connect/tokens/aaaa1111-bbbb-2222-cccc-333333333333/revoke"
    )
    assert res.status_code == 404
    assert res.json()["detail"] == "token not found"


def test_delete_account_calls_rpc(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    rpc_calls: list[str] = []

    def _build_user_client(_uid: str, _jwt: str | None = None) -> MagicMock:
        sb = MagicMock()
        rpc_chain = MagicMock()
        rpc_response = MagicMock()
        rpc_response.data = None
        rpc_chain.execute.return_value = rpc_response

        def _rpc(name: str, params: dict[str, Any] | None = None) -> MagicMock:
            rpc_calls.append(name)
            return rpc_chain

        sb.rpc.side_effect = _rpc
        return sb

    monkeypatch.setattr(db, "user_client", _build_user_client)
    res = client.delete("/account")
    assert res.status_code == 200
    assert res.json() == {"status": "deleted"}
    assert rpc_calls == ["delete_my_account"]


# ---------------------------------------------------------------------------
# entry deletion
# ---------------------------------------------------------------------------
ENTRY_ID = "aaaa1111-bbbb-2222-cccc-333333333333"


def _use_stored_entries(monkeypatch: pytest.MonkeyPatch, stored: set[tuple[str, str]]) -> None:
    """Back the entry lookup and delete with ``(user_id, entry_id)`` pairs."""

    def get_entry(user_id: str, _jwt: str, entry_id: str) -> dict[str, Any] | None:
        return {"id": entry_id} if (user_id, entry_id) in stored else None

    def delete_entry(user_id: str, _jwt: str, entry_id: str) -> None:
        stored.discard((user_id, entry_id))

    monkeypatch.setattr(db, "get_entry_by_id", get_entry)
    monkeypatch.setattr(db, "delete_entry", delete_entry)


def test_delete_entry_removes_it_once(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    stored = {(USER_ID, ENTRY_ID)}
    _use_stored_entries(monkeypatch, stored)

    first = client.delete(f"/entries/{ENTRY_ID}")

    assert first.status_code == 204
    assert stored == set()
    assert client.delete(f"/entries/{ENTRY_ID}").status_code == 404


def test_delete_entry_of_another_user_returns_404(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    other = ("99999999-8888-7777-6666-555555555555", ENTRY_ID)
    stored = {other}
    _use_stored_entries(monkeypatch, stored)

    res = client.delete(f"/entries/{ENTRY_ID}")

    assert res.status_code == 404
    assert stored == {other}


# ---------------------------------------------------------------------------
# single entry and pattern
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("occurrences", [[], [{"id": "o1"}]])
def test_get_entry_includes_its_occurrences(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    occurrences: list[dict[str, Any]],
) -> None:
    entry = {"id": ENTRY_ID, "summary": "ok"}
    tables = {"entries": [entry], "pattern_occurrences": occurrences}
    monkeypatch.setattr(db, "user_client", lambda _uid, _jwt=None: _stub_supabase(tables))

    res = client.get(f"/entries/{ENTRY_ID}")

    assert res.status_code == 200
    body = res.json()
    assert (body["id"], body["summary"]) == (ENTRY_ID, "ok")
    assert body["occurrences"] == occurrences


def test_get_pattern_includes_its_occurrences(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    pattern_id = "bbbb1111-cccc-2222-dddd-333333333333"
    tables = {
        "patterns": [{"id": pattern_id, "name": "Sunday dread"}],
        "pattern_occurrences": [{"id": "o1"}],
    }
    monkeypatch.setattr(db, "user_client", lambda _uid, _jwt=None: _stub_supabase(tables))

    res = client.get(f"/patterns/{pattern_id}")

    assert res.status_code == 200
    assert res.json()["name"] == "Sunday dread"
    assert res.json()["occurrences"] == [{"id": "o1"}]


def test_get_pattern_returns_404(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setattr(
        db, "user_client", lambda _uid, _jwt=None: _stub_supabase({"patterns": []})
    )

    res = client.get("/patterns/bbbb1111-cccc-2222-dddd-333333333333")

    assert res.status_code == 404
    assert res.json()["detail"] == "pattern not found"
