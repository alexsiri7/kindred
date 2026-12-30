"""Tests for lib.services.account — stubbed lib.db functions."""

from __future__ import annotations

from typing import Any

import pytest

from lib import db
from lib.services import account, tokens

USER_ID = "00000000-1111-2222-3333-444444444444"


def test_get_settings_applies_defaults_when_metadata_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(db, "get_auth_user", lambda _jwt: {"user_metadata": None})
    assert account.get_settings("fake-jwt") == {
        "timezone": None,
        "transcript_enabled": True,
        "crisis_disclaimer_acknowledged_at": None,
    }


def test_get_settings_returns_stored_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = {
        "timezone": "America/New_York",
        "transcript_enabled": False,
        "crisis_disclaimer_acknowledged_at": "2026-05-03T12:00:00Z",
    }
    monkeypatch.setattr(db, "get_auth_user", lambda _jwt: {"user_metadata": stored})
    assert account.get_settings("fake-jwt") == stored


def test_update_settings_forwards_patch_and_applies_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_update(user_id: str, jwt: str, patch: dict[str, Any]) -> dict[str, Any]:
        captured.update(user_id=user_id, jwt=jwt, patch=patch)
        return {"timezone": "Europe/London"}

    monkeypatch.setattr(db, "update_my_settings", fake_update)
    out = account.update_settings(USER_ID, "fake-jwt", {"timezone": "Europe/London"})
    assert captured == {
        "user_id": USER_ID,
        "jwt": "fake-jwt",
        "patch": {"timezone": "Europe/London"},
    }
    assert out == {
        "timezone": "Europe/London",
        "transcript_enabled": True,
        "crisis_disclaimer_acknowledged_at": None,
    }


def test_export_account_excludes_credential_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: dict[str, tuple[str, str]] = {}

    def fake_fetch(
        user_id: str,
        jwt_token: str | None,
        table: str,
        columns: str = "*",
        key: str = "id",
    ) -> list[dict[str, Any]]:
        requests[table] = (columns, key)
        if table == "connector_tokens":
            return [
                {
                    "id": "t1",
                    "created_at": "2026-05-01T00:00:00Z",
                    "last_used_at": None,
                    "expires_at": None,
                    "revoked_at": None,
                }
            ]
        if table == "entry_embeddings":
            return [{"entry_id": "e1", "content": "summary"}]
        return []

    monkeypatch.setattr(
        db,
        "get_auth_user",
        lambda _jwt: {"id": USER_ID, "user_metadata": {"transcript_enabled": False}},
    )
    monkeypatch.setattr(db, "fetch_all_rows", fake_fetch)
    monkeypatch.setattr(
        db, "list_oauth_grants", lambda _uid, _jwt: [{"client_id": "c1"}]
    )

    exported = account.export_account(USER_ID, "fake-jwt")
    assert requests["connector_tokens"] == (tokens.TOKEN_METADATA_COLUMNS, "id")
    assert "token" not in requests["connector_tokens"][0].split(",")
    assert requests["entry_embeddings"] == ("entry_id,content", "entry_id")
    assert "embedding" not in requests["entry_embeddings"][0].split(",")
    assert exported["settings"]["transcript_enabled"] is False
    assert exported["search_texts"] == [{"entry_id": "e1", "content": "summary"}]
    assert exported["oauth_grants"] == [{"client_id": "c1"}]


def test_export_account_orders_rows_oldest_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unordered = {
        table: [
            {"id": f"{table}-3", "created_at": "2026-05-03T00:00:00Z"},
            {"id": f"{table}-1", "created_at": "2026-05-01T00:00:00Z"},
            {"id": f"{table}-2", "created_at": "2026-05-02T00:00:00Z"},
        ]
        for table in ("entries", "patterns", "pattern_occurrences", "connector_tokens")
    }

    def fake_fetch(
        user_id: str,
        jwt_token: str | None,
        table: str,
        columns: str = "*",
        key: str = "id",
    ) -> list[dict[str, Any]]:
        return unordered.get(table, [])

    monkeypatch.setattr(db, "get_auth_user", lambda _jwt: {"id": USER_ID})
    monkeypatch.setattr(db, "fetch_all_rows", fake_fetch)
    monkeypatch.setattr(db, "list_oauth_grants", lambda _uid, _jwt: [])

    exported = account.export_account(USER_ID, "fake-jwt")
    for table in ("entries", "patterns", "pattern_occurrences", "connector_tokens"):
        assert [row["id"] for row in exported[table]] == [
            f"{table}-1",
            f"{table}-2",
            f"{table}-3",
        ]


def test_export_account_reads_occurrences_before_entries_and_patterns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_order: list[str] = []

    def fake_fetch(
        user_id: str,
        jwt_token: str | None,
        table: str,
        columns: str = "*",
        key: str = "id",
    ) -> list[dict[str, Any]]:
        read_order.append(table)
        return []

    monkeypatch.setattr(db, "get_auth_user", lambda _jwt: {"id": USER_ID})
    monkeypatch.setattr(db, "fetch_all_rows", fake_fetch)
    monkeypatch.setattr(db, "list_oauth_grants", lambda _uid, _jwt: [])

    account.export_account(USER_ID, "fake-jwt")
    occ_idx = read_order.index("pattern_occurrences")
    assert occ_idx < read_order.index("entries")
    assert occ_idx < read_order.index("patterns")


def test_export_account_fails_rather_than_returning_partial_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_fetch(
        user_id: str,
        jwt_token: str | None,
        table: str,
        columns: str = "*",
        key: str = "id",
    ) -> list[dict[str, Any]]:
        if table == "entries":
            raise RuntimeError("could not read every row of entries")
        return []

    monkeypatch.setattr(db, "get_auth_user", lambda _jwt: {"id": USER_ID})
    monkeypatch.setattr(db, "fetch_all_rows", fake_fetch)
    monkeypatch.setattr(db, "list_oauth_grants", lambda _uid, _jwt: [])

    with pytest.raises(RuntimeError, match="entries"):
        account.export_account(USER_ID, "fake-jwt")


def test_delete_account_delegates_with_caller_jwt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_delete(user_id: str, jwt_token: str) -> None:
        captured.update(user_id=user_id, jwt_token=jwt_token)

    monkeypatch.setattr(db, "delete_account", fake_delete)
    account.delete_account(USER_ID, "caller-jwt")
    assert captured == {"user_id": USER_ID, "jwt_token": "caller-jwt"}
