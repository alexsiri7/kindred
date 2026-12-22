"""Dynamic Client Registration tests (RFC 7591)."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

import oauth
import oauth_state
import settings as settings_module
from main import app


@pytest.fixture(autouse=True)
def _set_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module.settings, "mcp_base_url", "https://test.example.com")


@pytest.fixture(autouse=True)
def _clear_state() -> None:
    oauth_state.registered_clients.clear()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


async def test_register_returns_201_with_credentials(client: httpx.AsyncClient) -> None:
    res = await client.post(
        "/oauth/register",
        json={
            "client_name": "claude-ai",
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        },
    )
    assert res.status_code == 201
    data = res.json()
    assert "client_id" in data
    assert len(data["client_id"]) == 32  # uuid4().hex
    assert "client_secret" in data
    assert len(data["client_secret"]) >= 32
    assert data["client_name"] == "claude-ai"
    assert data["redirect_uris"] == ["https://claude.ai/api/mcp/auth_callback"]


async def test_register_persists_in_state_store(client: httpx.AsyncClient) -> None:
    res = await client.post(
        "/oauth/register",
        json={"client_name": "x", "redirect_uris": ["https://example.com/cb"]},
    )
    assert res.status_code == 201
    cid = res.json()["client_id"]
    assert cid in oauth_state.registered_clients
    assert oauth_state.registered_clients[cid]["redirect_uris"] == ["https://example.com/cb"]


async def test_register_assigns_distinct_client_ids(client: httpx.AsyncClient) -> None:
    body = {"client_name": "same", "redirect_uris": ["https://a/cb"]}
    r1 = await client.post("/oauth/register", json=body)
    r2 = await client.post("/oauth/register", json=body)
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json()["client_id"] != r2.json()["client_id"]


async def test_register_supplies_defaults_for_omitted_fields(
    client: httpx.AsyncClient,
) -> None:
    res = await client.post(
        "/oauth/register", json={"redirect_uris": ["https://example.com/cb"]}
    )
    assert res.status_code == 201
    data = res.json()
    assert data["grant_types"] == ["authorization_code"]
    assert data["response_types"] == ["code"]
    assert data["scope"] == "mcp"


async def test_register_persists_to_db(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /oauth/register must call save_registered_client() with the new client_id."""
    saved: list[str] = []
    monkeypatch.setattr(oauth, "save_registered_client", lambda cid, e: saved.append(cid))
    res = await client.post(
        "/oauth/register",
        json={"client_name": "x", "redirect_uris": ["https://example.com/cb"]},
    )
    assert res.status_code == 201
    assert saved == [res.json()["client_id"]]


async def test_register_keeps_only_the_secret_hash(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved: list[dict[str, Any]] = []
    monkeypatch.setattr(oauth, "save_registered_client", lambda _cid, e: saved.append(e))
    res = await client.post("/oauth/register", json={"redirect_uris": ["https://example.com/cb"]})
    data = res.json()
    secret_hash = hashlib.sha256(data["client_secret"].encode()).hexdigest()
    assert saved[0]["client_secret"] == secret_hash
    in_memory = oauth_state.registered_clients[data["client_id"]]
    assert in_memory["client_secret"] == secret_hash


# ---------------------------------------------------------------------------
# client_name sanitizing (SEC-017)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("Café Client 2.0 (dev)", "Café Client 2.0 (dev)"),
        ("evil\r\nINFO forged\x1b[2K\u2028line", "evil INFO forged [2K line"),
        ("A" * 5000, "A" * 100),
        (None, ""),
        (["evil\nname"], ""),
    ],
)
async def test_register_keeps_client_name_to_one_bounded_line(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sent: object,
    kept: str,
) -> None:
    saved: list[dict[str, Any]] = []
    monkeypatch.setattr(oauth, "save_registered_client", lambda _cid, e: saved.append(e))
    with caplog.at_level(logging.INFO, logger="oauth"):
        res = await client.post(
            "/oauth/register",
            json={"client_name": sent, "redirect_uris": ["https://example.com/cb"]},
        )
    assert res.status_code == 201
    assert res.json()["client_name"] == kept
    assert saved[0]["client_name"] == kept
    messages = [rec.getMessage() for rec in caplog.records if rec.name == "oauth"]
    assert messages
    assert all(len(m.splitlines()) == 1 and len(m) < 250 for m in messages)


# ---------------------------------------------------------------------------
# redirect_uri validation (SEC-003 / SEC-004)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "redirect_uris",
    [
        ["javascript:alert(1)//"],
        ["data:text/html,x"],
        ["http://evil.example/cb"],
        "https://a.example/cb",  # a string, not a list
        [],
        ["https://a.example/cb#frag"],
    ],
)
async def test_register_rejects_invalid_redirect_uris(
    client: httpx.AsyncClient, redirect_uris: object
) -> None:
    res = await client.post(
        "/oauth/register",
        json={"client_name": "x", "redirect_uris": redirect_uris},
    )
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_redirect_uri"


async def test_register_accepts_https_and_loopback_http(client: httpx.AsyncClient) -> None:
    res = await client.post(
        "/oauth/register",
        json={
            "client_name": "x",
            "redirect_uris": ["https://a.example/cb", "http://127.0.0.1:33418/cb"],
        },
    )
    assert res.status_code == 201
