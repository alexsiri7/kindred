"""Tests for lib.services.tokens — stubbed lib.db functions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from lib import db
from lib.services import tokens
from lib.settings import settings as lib_settings

USER_ID = "00000000-1111-2222-3333-444444444444"
TOKEN_ID = "aaaa1111-bbbb-2222-cccc-333333333333"


def test_mint_token_returns_url_safe_token(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_insert(
        user_id: str, jwt_token: str, token: str, expires_at: str
    ) -> dict[str, Any]:
        captured.update(
            user_id=user_id, jwt_token=jwt_token, token=token, expires_at=expires_at
        )
        return {
            "created_at": "2026-05-01T00:00:00Z",
            "expires_at": "2026-07-30T00:00:00Z",
        }

    monkeypatch.setattr(db, "insert_connector_token", fake_insert)
    out = tokens.mint_token(USER_ID, "fake-jwt")
    assert isinstance(out["token"], str)
    assert len(out["token"]) > 20
    assert captured["user_id"] == USER_ID
    assert captured["jwt_token"] == "fake-jwt"
    assert captured["token"] == out["token"]
    assert out["created_at"] == "2026-05-01T00:00:00Z"
    assert out["expires_at"] == "2026-07-30T00:00:00Z"


def test_mint_token_writes_expires_at_from_ttl_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_insert(
        user_id: str, jwt_token: str, token: str, expires_at: str
    ) -> dict[str, Any]:
        captured["expires_at"] = expires_at
        return {}

    monkeypatch.setattr(db, "insert_connector_token", fake_insert)
    monkeypatch.setattr(lib_settings, "connector_token_ttl_days", 14)

    before = datetime.now(UTC)
    tokens.mint_token(USER_ID, "fake-jwt")
    after = datetime.now(UTC)

    expires_at = datetime.fromisoformat(captured["expires_at"])
    assert before + timedelta(days=14) <= expires_at <= after + timedelta(days=14)


def test_lookup_token_returns_user_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "find_connector_token_user", lambda _t: USER_ID)
    assert tokens.lookup_token("any-token") == USER_ID


def test_lookup_token_returns_none_when_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(db, "find_connector_token_user", lambda _t: None)
    assert tokens.lookup_token("nope") is None


def test_list_tokens_passes_metadata_columns_and_returns_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {
            "id": TOKEN_ID,
            "created_at": "2026-05-01T00:00:00Z",
            "last_used_at": None,
            "expires_at": "2026-07-30T00:00:00Z",
            "revoked_at": None,
        }
    ]
    captured: dict[str, Any] = {}

    def fake_list(user_id: str, jwt_token: str, columns: str) -> list[dict[str, Any]]:
        captured.update(user_id=user_id, jwt_token=jwt_token, columns=columns)
        return rows

    monkeypatch.setattr(db, "list_connector_tokens", fake_list)
    out = tokens.list_tokens(USER_ID, "fake-jwt")
    assert out == rows
    assert captured == {
        "user_id": USER_ID,
        "jwt_token": "fake-jwt",
        "columns": tokens.TOKEN_METADATA_COLUMNS,
    }
    assert "token" not in captured["columns"].split(",")


def test_revoke_token_updates_revoked_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    updated_row = {"id": TOKEN_ID, "revoked_at": "2026-05-04T12:00:00Z"}

    def fake_revoke(
        user_id: str, jwt_token: str, token_id: str, revoked_at: str
    ) -> dict[str, Any]:
        captured.update(
            user_id=user_id,
            jwt_token=jwt_token,
            token_id=token_id,
            revoked_at=revoked_at,
        )
        return updated_row

    monkeypatch.setattr(db, "revoke_connector_token", fake_revoke)
    out = tokens.revoke_token(USER_ID, "fake-jwt", TOKEN_ID)
    assert out == updated_row
    datetime.fromisoformat(captured["revoked_at"])
    assert captured["user_id"] == USER_ID
    assert captured["jwt_token"] == "fake-jwt"
    assert captured["token_id"] == TOKEN_ID


def test_revoke_token_raises_when_no_row_updated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(db, "revoke_connector_token", lambda *a, **k: None)
    with pytest.raises(LookupError):
        tokens.revoke_token(USER_ID, "fake-jwt", TOKEN_ID)
