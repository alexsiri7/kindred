"""Tests for the per-request user JWT minted by ``db.user_client``.

Without these, an ``aud`` or ``role`` typo silently breaks RLS — PostgREST
returns empty data, not an error, and tools just go quiet.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

import httpx
import jwt
import pytest
from postgrest.exceptions import APIError

from lib import db
from lib import settings as settings_module

JWT_SECRET = "test-jwt-secret-needs-to-be-at-least-32-bytes-long"
USER_ID = "11111111-2222-3333-4444-555555555555"
TOKEN_ID = "aaaa1111-bbbb-2222-cccc-333333333333"


@pytest.fixture
def _supabase_jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module.settings, "supabase_jwt_secret", JWT_SECRET)


@pytest.fixture(autouse=True)
def _supabase_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # user_client() builds a real SyncPostgrestClient, which validates its
    # base_url eagerly even though these tests never send a request.
    monkeypatch.setattr(settings_module.settings, "supabase_url", "https://example.supabase.co")
    monkeypatch.setattr(settings_module.settings, "supabase_anon_key", "test-anon-key")


def test_user_client_jwt_signed_with_supabase_jwt_secret(
    _supabase_jwt_secret: None,
) -> None:
    token = db._supabase_user_jwt(USER_ID)
    payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], audience="authenticated")
    assert payload["sub"] == USER_ID


def test_user_client_jwt_role_and_aud_are_authenticated(
    _supabase_jwt_secret: None,
) -> None:
    """Both claims must be ``authenticated`` or PostgREST 401s the request."""
    token = db._supabase_user_jwt(USER_ID)
    payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], audience="authenticated")
    assert payload["role"] == "authenticated"
    assert payload["aud"] == "authenticated"


def test_user_client_jwt_short_ttl(_supabase_jwt_secret: None) -> None:
    """5-minute TTL prevents long-lived JWT reuse across requests."""
    before = int(datetime.now(UTC).timestamp())
    token = db._supabase_user_jwt(USER_ID)
    payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], audience="authenticated")
    ttl = payload["exp"] - before
    assert 0 < ttl <= 5 * 60 + 5  # +5s tolerance for slow CI clocks


def test_user_client_raises_when_secret_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module.settings, "supabase_jwt_secret", "")
    with pytest.raises(RuntimeError, match="SUPABASE_JWT_SECRET"):
        db._supabase_user_jwt(USER_ID)


def test_user_client_attaches_jwt_in_its_own_headers(
    _supabase_jwt_secret: None,
) -> None:
    """``user_client`` (MCP flow, no explicit JWT) carries the minted JWT in
    its own ``Authorization`` header, not on a shared/mutated client."""
    client = db.user_client(USER_ID, None)
    auth_header = client.headers["Authorization"]
    assert auth_header.startswith("Bearer ")
    payload = jwt.decode(
        auth_header.removeprefix("Bearer "),
        JWT_SECRET,
        algorithms=["HS256"],
        audience="authenticated",
    )
    assert payload["sub"] == USER_ID


def test_user_client_passes_through_provided_jwt() -> None:
    """``user_client(uid, jwt)`` (web flow) attaches the caller-supplied JWT verbatim."""
    client = db.user_client(USER_ID, "caller-supplied-jwt")
    assert client.headers["Authorization"] == "Bearer caller-supplied-jwt"


def test_user_client_returns_distinct_clients_per_call() -> None:
    """Each call must return its own client — never a shared/cached one,
    or concurrent requests can race and send another user's JWT (SEC-001)."""
    first = db.user_client(USER_ID, "jwt-a")
    second = db.user_client(USER_ID, "jwt-b")
    assert first is not second
    assert first.headers["Authorization"] == "Bearer jwt-a"
    assert second.headers["Authorization"] == "Bearer jwt-b"


def _postgrest_ilike(pattern: str, value: str) -> bool:
    """PostgREST rewrites every ``*`` to ``%``, escaped or not, before Postgres
    evaluates the ILIKE pattern."""
    tokens = re.findall(r"\\.|.", pattern.replace("*", "%"), re.DOTALL)
    wildcards = {"%": ".*", "_": "."}
    regex = "".join(wildcards.get(t) or re.escape(t[-1]) for t in tokens)
    return re.fullmatch(regex, value, re.DOTALL | re.IGNORECASE) is not None


@pytest.fixture
def _stored_patterns(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    names: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        assert params["user_id"] == f"eq.{USER_ID}"
        pattern = params["name"].removeprefix("ilike.")
        rows = [{"name": n} for n in names if _postgrest_ilike(pattern, n)]
        return httpx.Response(200, json=rows[: int(params.get("limit", len(rows)))])

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(db, "_http", lambda: client)
    return names


@pytest.mark.parametrize(
    ("name", "other"),
    [
        ("100% Dread", "100 percent dread"),
        ("Work_Dread", "work dread"),
        ("Work*Dread", "work dread"),
        ("Work*Dread", "work%dread"),
        ("*Work* Dread", "*work! dread"),
        ("Work\\Dread", "workdread"),
        ("Work\\*Dread", "work\\-dread"),
    ],
)
def test_find_pattern_by_name_matches_wildcard_characters_literally(
    _stored_patterns: list[str], name: str, other: str
) -> None:
    _stored_patterns.append(other)
    assert db.find_pattern_by_name(USER_ID, "jwt", name) is None

    _stored_patterns.append(name)
    assert db.find_pattern_by_name(USER_ID, "jwt", name.lower()) == {"name": name}


def _record_requests(
    monkeypatch: pytest.MonkeyPatch, response: httpx.Response
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(db, "_http", lambda: client)
    return requests


def test_update_pattern_seen_increments_in_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading the count here and writing it back would lose concurrent logs."""
    requests = _record_requests(monkeypatch, httpx.Response(204))
    db.update_pattern_seen(USER_ID, "jwt", "pattern-1")
    [request] = requests
    assert (request.method, request.url.path) == ("POST", "/rest/v1/rpc/record_pattern_seen")
    assert json.loads(request.content) == {"p_pattern_id": "pattern-1"}


def test_update_my_settings_sends_only_the_supplied_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = {"transcript_enabled": False, "timezone": "Europe/London"}
    requests = _record_requests(monkeypatch, httpx.Response(200, json=stored))
    assert db.update_my_settings(USER_ID, "jwt", {"transcript_enabled": False}) == stored
    [request] = requests
    assert (request.method, request.url.path) == ("POST", "/rest/v1/rpc/update_my_settings")
    assert json.loads(request.content) == {"p_transcript_enabled": False}


def test_update_my_settings_raises_when_there_is_no_user_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _record_requests(monkeypatch, httpx.Response(200, json=None))
    with pytest.raises(RuntimeError):
        db.update_my_settings(USER_ID, "jwt", {"timezone": "UTC"})


def test_insert_entry_saves_entry_and_embedding_via_rpc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry_id = "55555555-6666-7777-8888-999999999999"
    transcript = [{"role": "user", "content": "hi"}]
    requests = _record_requests(monkeypatch, httpx.Response(200, json=entry_id))
    out = db.insert_entry(
        USER_ID,
        "jwt",
        "2026-05-01",
        "today was hard",
        "heavy",
        transcript,
        [0.1, 0.2],
    )
    assert out == entry_id
    [request] = requests
    assert (request.method, request.url.path) == ("POST", "/rest/v1/rpc/save_entry")
    assert json.loads(request.content) == {
        "p_date": "2026-05-01",
        "p_summary": "today was hard",
        "p_mood": "heavy",
        "p_transcript": transcript,
        "p_embedding": [0.1, 0.2],
    }


def test_insert_connector_token_writes_user_token_and_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inserted = {
        "created_at": "2026-05-01T00:00:00Z",
        "expires_at": "2026-07-30T00:00:00+00:00",
    }
    requests = _record_requests(monkeypatch, httpx.Response(201, json=[inserted]))
    out = db.insert_connector_token(
        USER_ID, "jwt", "raw-token", "2026-07-30T00:00:00+00:00"
    )
    assert out == inserted
    [request] = requests
    assert (request.method, request.url.path) == ("POST", "/rest/v1/connector_tokens")
    assert request.headers["Authorization"] == "Bearer jwt"
    assert json.loads(request.content) == {
        "user_id": USER_ID,
        "token": "raw-token",
        "expires_at": "2026-07-30T00:00:00+00:00",
    }


def test_list_connector_tokens_filters_by_user_and_selects_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [{"id": TOKEN_ID, "created_at": "2026-05-01T00:00:00Z"}]
    requests = _record_requests(monkeypatch, httpx.Response(200, json=rows))
    out = db.list_connector_tokens(USER_ID, "jwt", "id,created_at")
    assert out == rows
    [request] = requests
    assert (request.method, request.url.path) == ("GET", "/rest/v1/connector_tokens")
    assert request.headers["Authorization"] == "Bearer jwt"
    assert request.url.params["user_id"] == f"eq.{USER_ID}"
    assert request.url.params["select"] == "id,created_at"
    assert request.url.params["order"] == "created_at.desc"


def test_revoke_connector_token_scopes_update_to_id_and_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updated = {"id": TOKEN_ID, "revoked_at": "2026-05-04T12:00:00+00:00"}
    requests = _record_requests(monkeypatch, httpx.Response(200, json=[updated]))
    out = db.revoke_connector_token(
        USER_ID, "jwt", TOKEN_ID, "2026-05-04T12:00:00+00:00"
    )
    assert out == updated
    [request] = requests
    assert (request.method, request.url.path) == ("PATCH", "/rest/v1/connector_tokens")
    assert request.headers["Authorization"] == "Bearer jwt"
    assert request.url.params["id"] == f"eq.{TOKEN_ID}"
    assert request.url.params["user_id"] == f"eq.{USER_ID}"
    assert json.loads(request.content) == {"revoked_at": "2026-05-04T12:00:00+00:00"}


def test_revoke_connector_token_returns_none_when_no_row_matched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _record_requests(monkeypatch, httpx.Response(200, json=[]))
    assert (
        db.revoke_connector_token(
            USER_ID, "jwt", TOKEN_ID, "2026-05-04T12:00:00+00:00"
        )
        is None
    )


def test_delete_entry_only_targets_the_owners_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _record_requests(monkeypatch, httpx.Response(200, json=[]))

    db.delete_entry(USER_ID, "jwt", "entry-1")

    [request] = requests
    assert (request.method, request.url.path) == ("DELETE", "/rest/v1/entries")
    assert request.url.params["user_id"] == f"eq.{USER_ID}"
    assert request.url.params["id"] == "eq.entry-1"


def test_failed_delete_entry_keeps_entry_and_embedding_searchable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry_row = {"id": "entry-1", "user_id": USER_ID, "summary": "today was hard"}
    embedding_row = {"entry_id": "entry-1", "similarity": 0.9, "content": "today was hard"}
    entries = {"entry-1": entry_row}
    embeddings = {"entry-1": embedding_row}
    fail_entries_delete = True

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE" and request.url.path == "/rest/v1/entry_embeddings":
            entry_id = request.url.params["entry_id"].removeprefix("eq.")
            embeddings.pop(entry_id, None)
            return httpx.Response(200, json=[])
        if request.method == "DELETE" and request.url.path == "/rest/v1/entries":
            if fail_entries_delete:
                return httpx.Response(500, json={"message": "boom"})
            entry_id = request.url.params["id"].removeprefix("eq.")
            entries.pop(entry_id, None)
            embeddings.pop(entry_id, None)
            return httpx.Response(200, json=[])
        if request.method == "GET" and request.url.path == "/rest/v1/entries":
            entry_id = request.url.params["id"].removeprefix("eq.")
            row = entries.get(entry_id)
            return httpx.Response(200, json=[row] if row else [])
        if request.method == "POST" and request.url.path == "/rest/v1/rpc/match_entries":
            return httpx.Response(200, json=list(embeddings.values()))
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(db, "_http", lambda: client)

    with pytest.raises(APIError):
        db.delete_entry(USER_ID, "jwt", "entry-1")

    assert db.get_entry_by_id(USER_ID, "jwt", "entry-1") == entry_row
    assert db.match_entries(USER_ID, "jwt", [0.1, 0.2]) == [embedding_row]

    fail_entries_delete = False
    db.delete_entry(USER_ID, "jwt", "entry-1")

    assert db.get_entry_by_id(USER_ID, "jwt", "entry-1") is None
    assert db.match_entries(USER_ID, "jwt", [0.1, 0.2]) == []


PID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@pytest.mark.parametrize(
    ("function", "args", "expected"),
    [
        ("get_entry_by_id", ("e1",), {"id": "eq.e1", "limit": "1"}),
        (
            "get_entry_by_date",
            ("2026-05-01",),
            {"date": "eq.2026-05-01", "order": "created_at.desc", "limit": "1"},
        ),
        ("list_recent_entries", (3,), {"order": "date.desc", "limit": "3"}),
        ("update_entry", ("e1", {"mood": "calm"}), {"id": "eq.e1"}),
        (
            "list_patterns",
            ("2026-05-01",),
            {"last_seen_at": "gte.2026-05-01", "order": "last_seen_at.desc"},
        ),
        ("get_pattern", (PID,), {"id": f"eq.{PID}", "limit": "1"}),
        (
            "list_occurrences",
            ("p1", "2026-05-01"),
            {"pattern_id": "eq.p1", "date": "gte.2026-05-01", "order": "date.desc"},
        ),
        (
            "list_occurrences_for_entry",
            ("e1",),
            {"entry_id": "eq.e1", "order": "created_at.desc"},
        ),
    ],
)
def test_queries_are_scoped_to_the_user(
    monkeypatch: pytest.MonkeyPatch,
    function: str,
    args: tuple[Any, ...],
    expected: dict[str, str],
) -> None:
    requests = _record_requests(monkeypatch, httpx.Response(200, json=[]))

    getattr(db, function)(USER_ID, "jwt", *args)

    [request] = requests
    wanted = {"user_id": f"eq.{USER_ID}", **expected}
    assert {name: request.url.params.get(name) for name in wanted} == wanted
