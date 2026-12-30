"""Tests for lib.services.entries — patched lib.db + lib.embeddings."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from openai import APIStatusError, OpenAI
from postgrest.exceptions import APIError

from lib import db, embeddings
from lib import settings as settings_module
from lib.errors import InvalidInputError
from lib.services import entries as entries_service

USER_ID = "00000000-1111-2222-3333-444444444444"
ENTRY_ID = "55555555-6666-7777-8888-999999999999"


def test_save_entry_embeds_then_inserts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_embed(text: str) -> list[float]:
        assert text == "today was hard"
        calls.append("embed")
        return [0.1, 0.2, 0.3]

    def fake_insert_entry(
        user_id: str,
        jwt_token: str | None,
        date: str,
        summary: str,
        mood: str | None,
        transcript: list[dict[str, str]] | None,
        embedding: list[float],
    ) -> str:
        assert user_id == USER_ID
        assert jwt_token is None
        assert date == "2026-05-01"
        assert summary == "today was hard"
        assert mood is None
        assert transcript is None
        assert embedding == [0.1, 0.2, 0.3]
        calls.append("insert_entry")
        return ENTRY_ID

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    monkeypatch.setattr(db, "insert_entry", fake_insert_entry)

    result = entries_service.save_entry(USER_ID, None, "2026-05-01", "today was hard")
    assert result == ENTRY_ID
    assert calls == ["embed", "insert_entry"]


def _fake_save_environment(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_embedding: bool = False,
    fail_db: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[httpx.Request]]:
    entries_store: list[dict[str, Any]] = []
    embeddings_store: list[dict[str, Any]] = []
    requests: list[httpx.Request] = []
    embedding_attempts = 0
    db_attempts = 0

    def handle_embed(request: httpx.Request) -> httpx.Response:
        nonlocal embedding_attempts
        requests.append(request)
        embedding_attempts += 1
        if fail_embedding and embedding_attempts == 1:
            return httpx.Response(500, json={"error": {"message": "embedding down"}})
        return httpx.Response(
            200,
            json={
                "data": [{"embedding": [0.1, 0.2, 0.3], "index": 0, "object": "embedding"}],
                "model": embeddings.EMBEDDING_MODEL,
                "object": "list",
                "usage": {"prompt_tokens": 3, "total_tokens": 3},
            },
        )

    def handle_supabase(request: httpx.Request) -> httpx.Response:
        nonlocal db_attempts
        requests.append(request)
        body = json.loads(request.content) if request.content else {}
        if request.url.path == "/rest/v1/rpc/save_entry":
            db_attempts += 1
            if fail_db and db_attempts == 1:
                return httpx.Response(500, json={"message": "db down", "code": "XX000"})
            entries_store.append({"id": ENTRY_ID, "summary": body["p_summary"]})
            embeddings_store.append(
                {
                    "entry_id": ENTRY_ID,
                    "embedding": body["p_embedding"],
                    "content": body["p_summary"],
                }
            )
            return httpx.Response(200, json=ENTRY_ID)
        if request.url.path == "/rest/v1/entries":
            entries_store.append({"id": ENTRY_ID, **body})
            return httpx.Response(201, json=[{"id": ENTRY_ID, **body}])
        if request.url.path == "/rest/v1/rpc/match_entries":
            rows = [
                {"entry_id": row["entry_id"], "similarity": 0.9, "content": row["content"]}
                for row in embeddings_store
            ]
            return httpx.Response(200, json=rows[: body.get("match_count", len(rows))])
        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")

    monkeypatch.setattr(settings_module.settings, "supabase_url", "https://example.supabase.co")
    monkeypatch.setattr(settings_module.settings, "supabase_anon_key", "test-anon-key")
    db_client = httpx.Client(transport=httpx.MockTransport(handle_supabase))
    monkeypatch.setattr(db, "_http", lambda: db_client)
    ai_client = OpenAI(
        api_key="k",
        base_url="https://embeddings.test",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handle_embed)),
    )
    monkeypatch.setattr(embeddings, "_client", lambda: ai_client)
    return entries_store, embeddings_store, requests


@pytest.mark.parametrize("failure_mode", ["embedding", "database"])
def test_save_entry_failure_leaves_no_entry_and_retry_is_searchable(
    monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    entries_store, embeddings_store, _ = _fake_save_environment(
        monkeypatch,
        fail_embedding=failure_mode == "embedding",
        fail_db=failure_mode == "database",
    )

    with pytest.raises((APIStatusError, APIError)):
        entries_service.save_entry(USER_ID, "jwt", "2026-05-01", "today was hard")

    assert entries_store == []
    assert embeddings_store == []

    saved_id = entries_service.save_entry(USER_ID, "jwt", "2026-05-01", "today was hard")
    assert saved_id == ENTRY_ID
    assert len(entries_store) == 1
    assert len(embeddings_store) == 1
    assert [
        row["entry_id"] for row in entries_service.search_entries(USER_ID, "jwt", "hard")
    ] == [ENTRY_ID]


def test_save_entry_rejects_blank_summary_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries_store, embeddings_store, requests = _fake_save_environment(monkeypatch)

    with pytest.raises(InvalidInputError, match="cannot embed empty text"):
        entries_service.save_entry(USER_ID, "jwt", "2026-05-01", "   ")

    assert requests == []
    assert entries_store == []
    assert embeddings_store == []


def test_search_rejects_empty_query() -> None:
    with pytest.raises(ValueError):
        entries_service.search_entries(USER_ID, None, "   ")


@pytest.mark.parametrize(
    ("query", "limit", "reason"),
    [
        ("x" * 2001, 5, "at most 2000 characters"),
        ("loneliness", 51, "between 0 and 50"),
        ("loneliness", -1, "between 0 and 50"),
    ],
)
def test_search_rejects_out_of_bounds_before_embedding(
    monkeypatch: pytest.MonkeyPatch, query: str, limit: int, reason: str
) -> None:
    embedded: list[str] = []
    monkeypatch.setattr(embeddings, "embed", embedded.append)
    with pytest.raises(InvalidInputError, match=reason):
        entries_service.search_entries(USER_ID, None, query, limit)
    assert embedded == []


def test_search_accepts_the_largest_query_and_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(embeddings, "embed", lambda _text: [0.1])
    monkeypatch.setattr(db, "match_entries", lambda _uid, _jwt, _vector, limit: [{"n": limit}])
    assert entries_service.search_entries(USER_ID, None, "x" * 2000, 50) == [{"n": 50}]


def test_list_recent_entries_rejects_large_limit_before_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[int] = []
    monkeypatch.setattr(db, "list_recent_entries", lambda _uid, _jwt, limit: reads.append(limit))
    with pytest.raises(InvalidInputError, match="between 0 and 50"):
        entries_service.list_recent_entries(USER_ID, None, 51)
    assert reads == []


def test_get_entry_by_date_or_id_requires_exactly_one_arg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError):
        entries_service.get_entry_by_date_or_id(USER_ID, None)
    with pytest.raises(ValueError):
        entries_service.get_entry_by_date_or_id(
            USER_ID, None, date="2026-05-01", entry_id=ENTRY_ID
        )


def test_update_entry_patches_summary_and_reembeds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_update_entry(
        user_id: str, jwt_token: str | None, entry_id: str, patch: dict[str, Any]
    ) -> dict[str, Any]:
        assert user_id == USER_ID
        assert entry_id == ENTRY_ID
        assert patch == {"summary": "new summary"}
        calls.append("update_entry")
        return {"id": ENTRY_ID, "summary": "new summary"}

    def fake_embed(text: str) -> list[float]:
        assert text == "new summary"
        calls.append("embed")
        return [0.1, 0.2, 0.3]

    def fake_update_embedding(
        user_id: str,
        jwt_token: str | None,
        entry_id: str,
        embedding: list[float],
        content: str,
    ) -> None:
        assert user_id == USER_ID
        assert entry_id == ENTRY_ID
        assert embedding == [0.1, 0.2, 0.3]
        assert content == "new summary"
        calls.append("update_embedding")

    monkeypatch.setattr(db, "update_entry", fake_update_entry)
    monkeypatch.setattr(embeddings, "embed", fake_embed)
    monkeypatch.setattr(db, "update_embedding", fake_update_embedding)

    result = entries_service.update_entry(USER_ID, None, entry_id=ENTRY_ID, summary="new summary")
    assert result["id"] == ENTRY_ID
    assert calls == ["embed", "update_entry", "update_embedding"]


def test_update_entry_mood_only_no_reembed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_update_entry(
        user_id: str, jwt_token: str | None, entry_id: str, patch: dict[str, Any]
    ) -> dict[str, Any]:
        assert patch == {"mood": "calm"}
        calls.append("update_entry")
        return {"id": ENTRY_ID, "mood": "calm"}

    monkeypatch.setattr(db, "update_entry", fake_update_entry)

    result = entries_service.update_entry(USER_ID, None, entry_id=ENTRY_ID, mood="calm")
    assert result["id"] == ENTRY_ID
    assert calls == ["update_entry"]


def test_update_entry_raises_on_empty_patch() -> None:
    with pytest.raises(ValueError, match="at least one field"):
        entries_service.update_entry(USER_ID, None, entry_id=ENTRY_ID)


def test_update_entry_raises_when_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "update_entry", lambda *a, **k: None)
    with pytest.raises(LookupError):
        entries_service.update_entry(USER_ID, None, entry_id=ENTRY_ID, mood="sad")


def test_update_entry_requires_exactly_one_identifier() -> None:
    # Neither provided
    with pytest.raises(ValueError, match="exactly one"):
        entries_service.update_entry(USER_ID, None, mood="calm")

    # Both provided
    with pytest.raises(ValueError, match="exactly one"):
        entries_service.update_entry(
            USER_ID, None, date="2026-05-01", entry_id=ENTRY_ID, mood="calm"
        )


def test_update_entry_by_date_resolves_and_patches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Happy path: caller supplies date instead of entry_id."""
    calls: list[str] = []

    def fake_get_entry_by_date(
        user_id: str, jwt_token: str | None, date: str
    ) -> dict[str, Any]:
        assert user_id == USER_ID
        assert date == "2026-05-01"
        calls.append("get_entry_by_date")
        return {"id": ENTRY_ID, "summary": "old"}

    def fake_update_entry(
        user_id: str, jwt_token: str | None, entry_id: str, patch: dict[str, Any]
    ) -> dict[str, Any]:
        assert entry_id == ENTRY_ID
        assert patch == {"mood": "calm"}
        calls.append("update_entry")
        return {"id": ENTRY_ID, "mood": "calm"}

    monkeypatch.setattr(db, "get_entry_by_date", fake_get_entry_by_date)
    monkeypatch.setattr(db, "update_entry", fake_update_entry)

    result = entries_service.update_entry(USER_ID, None, date="2026-05-01", mood="calm")
    assert result["id"] == ENTRY_ID
    assert calls == ["get_entry_by_date", "update_entry"]


def test_update_entry_by_date_raises_when_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Date does not match any entry → LookupError."""
    monkeypatch.setattr(db, "get_entry_by_date", lambda *a, **k: None)

    with pytest.raises(LookupError, match="entry not found"):
        entries_service.update_entry(USER_ID, None, date="2099-01-01", mood="sad")


def test_update_entry_transcript_only_no_reembed(monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = [{"role": "user", "content": "Hello"}]

    def fake_update_entry(
        user_id: str, jwt_token: str | None, entry_id: str, patch: dict[str, Any]
    ) -> dict[str, Any]:
        assert patch == {"transcript": transcript}
        return {"id": ENTRY_ID, "transcript": transcript}

    monkeypatch.setattr(db, "update_entry", fake_update_entry)
    monkeypatch.setattr(db, "transcript_enabled", lambda *a, **k: True)

    result = entries_service.update_entry(USER_ID, None, entry_id=ENTRY_ID, transcript=transcript)
    assert result["id"] == ENTRY_ID


# ---------------------------------------------------------------------------
# transcript_enabled enforcement (SEC-005)
# ---------------------------------------------------------------------------


def test_save_entry_drops_transcript_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_insert_entry(
        user_id: str,
        jwt_token: str | None,
        date: str,
        summary: str,
        mood: str | None,
        transcript: list[dict[str, str]] | None,
        embedding: list[float],
    ) -> str:
        captured["transcript"] = transcript
        return ENTRY_ID

    monkeypatch.setattr(db, "insert_entry", fake_insert_entry)
    monkeypatch.setattr(embeddings, "embed", lambda text: [0.1])
    monkeypatch.setattr(db, "transcript_enabled", lambda *a, **k: False)

    entries_service.save_entry(
        USER_ID, None, "2026-05-01", "today", transcript=[{"role": "user", "content": "hi"}]
    )
    assert captured["transcript"] is None


def test_save_entry_keeps_transcript_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = [{"role": "user", "content": "hi"}]
    captured: dict[str, Any] = {}

    def fake_insert_entry(
        user_id: str,
        jwt_token: str | None,
        date: str,
        summary: str,
        mood: str | None,
        t: list[dict[str, str]] | None,
        embedding: list[float],
    ) -> str:
        captured["transcript"] = t
        return ENTRY_ID

    monkeypatch.setattr(db, "insert_entry", fake_insert_entry)
    monkeypatch.setattr(embeddings, "embed", lambda text: [0.1])
    monkeypatch.setattr(db, "transcript_enabled", lambda *a, **k: True)

    entries_service.save_entry(USER_ID, None, "2026-05-01", "today", transcript=transcript)
    assert captured["transcript"] == transcript


def test_save_entry_does_not_check_setting_when_no_transcript_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked = []
    monkeypatch.setattr(db, "insert_entry", lambda *a, **k: ENTRY_ID)
    monkeypatch.setattr(embeddings, "embed", lambda text: [0.1])
    monkeypatch.setattr(
        db, "transcript_enabled", lambda *a, **k: checked.append(1) or True
    )

    entries_service.save_entry(USER_ID, None, "2026-05-01", "today")
    assert checked == []


def test_update_entry_drops_transcript_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_update_entry(
        user_id: str, jwt_token: str | None, entry_id: str, patch: dict[str, Any]
    ) -> dict[str, Any]:
        captured["patch"] = patch
        return {"id": ENTRY_ID, **patch}

    monkeypatch.setattr(db, "update_entry", fake_update_entry)
    monkeypatch.setattr(db, "update_embedding", lambda *a, **k: None)
    monkeypatch.setattr(embeddings, "embed", lambda text: [0.1])
    monkeypatch.setattr(db, "transcript_enabled", lambda *a, **k: False)

    result = entries_service.update_entry(
        USER_ID,
        None,
        entry_id=ENTRY_ID,
        summary="new summary here",
        transcript=[{"role": "user", "content": "hi"}],
    )
    assert "transcript" not in captured["patch"]
    assert result["id"] == ENTRY_ID


def test_update_entry_transcript_only_disabled_raises_clear_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(db, "transcript_enabled", lambda *a, **k: False)
    with pytest.raises(ValueError, match="transcript saving is turned off"):
        entries_service.update_entry(
            USER_ID, None, entry_id=ENTRY_ID, transcript=[{"role": "user", "content": "hi"}]
        )


def test_transcript_enabled_fails_closed_when_rpc_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeResponse:
        data = None

    class _FakeQuery:
        def execute(self) -> _FakeResponse:
            return _FakeResponse()

    class _FakeClient:
        def rpc(self, _name: str, _params: dict[str, Any]) -> _FakeQuery:
            return _FakeQuery()

    monkeypatch.setattr(db, "user_client", lambda *a, **k: _FakeClient())
    assert db.transcript_enabled(USER_ID, "jwt") is False


def test_get_entry_with_occurrences_raises_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(db, "get_entry_by_id", lambda *a, **k: None)
    with pytest.raises(LookupError):
        entries_service.get_entry_with_occurrences(USER_ID, None, ENTRY_ID)
