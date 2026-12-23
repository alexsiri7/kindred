"""Unauthenticated callers cannot exhaust the OAuth state (SEC-008, #149)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

import main
import oauth
import oauth_state
import settings as settings_module

REDIRECT_URI = "https://a.example/cb"
CAP = 3
STORES = (
    oauth_state.registered_clients,
    oauth_state.oauth_sessions,
    oauth_state.auth_codes,
    oauth_state.refresh_tokens,
)


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings_module.settings, "secret_key", "x" * 32)
    monkeypatch.setattr(settings_module.settings, "mcp_base_url", "https://test.example.com")
    monkeypatch.setattr(settings_module.settings, "mcp_rate_limit_disabled", False)
    monkeypatch.setattr(oauth, "save_registered_client", lambda cid, entry: None)
    for store in STORES:
        store.clear()
    yield
    for store in STORES:
        store.clear()


@pytest.fixture
def small_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oauth_state, "MAX_ENTRIES_PER_DICT", CAP)


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as c:
        yield c


def _seed_clients(*client_ids: str) -> None:
    for client_id in client_ids:
        oauth_state.registered_clients[client_id] = {
            "client_id": client_id,
            "redirect_uris": [REDIRECT_URI],
        }


def _expiring(**fields: Any) -> dict[str, Any]:
    return {**fields, "expires_at": datetime.now(UTC) + timedelta(minutes=5)}


async def _register(c: httpx.AsyncClient, ip: str | None = None) -> httpx.Response:
    return await c.post(
        "/oauth/register",
        json={"redirect_uris": [REDIRECT_URI]},
        headers={"X-Real-IP": ip} if ip else {},
    )


async def _authorize(c: httpx.AsyncClient, client_id: str) -> httpx.Response:
    return await c.get(
        "/oauth/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": "challenge",
        },
    )


@pytest.mark.parametrize("grants", [oauth_state.refresh_tokens, oauth_state.auth_codes])
async def test_full_registry_evicts_oldest_client_without_a_grant(
    client: httpx.AsyncClient, small_cap: None, grants: dict[str, Any]
) -> None:
    _seed_clients("granted", "unused-old", "unused-new")
    grants["grant"] = _expiring(client_id="granted")
    grants["lapsed"] = {
        "client_id": "unused-old",
        "expires_at": datetime.now(UTC) - timedelta(minutes=5),
    }

    res = await _register(client)

    assert res.status_code == 201
    assert list(oauth_state.registered_clients) == [
        "granted",
        "unused-new",
        res.json()["client_id"],
    ]


async def test_registry_full_of_granted_clients_returns_503(
    client: httpx.AsyncClient, small_cap: None
) -> None:
    _seed_clients("a", "b", "c")
    for client_id in "abc":
        oauth_state.refresh_tokens[f"rt-{client_id}"] = _expiring(client_id=client_id)

    res = await _register(client)

    assert res.status_code == 503
    assert int(res.headers["retry-after"]) >= 1
    # The web app reads errors cross-origin.
    assert res.headers["access-control-allow-origin"] == oauth.WEB_APP_ORIGIN
    assert list(oauth_state.registered_clients) == ["a", "b", "c"]


@pytest.mark.parametrize("grants", [oauth_state.refresh_tokens, oauth_state.auth_codes])
def test_full_grant_store_keeps_every_grant(small_cap: None, grants: dict[str, Any]) -> None:
    for key in ("g1", "g2", "g3"):
        grants[key] = _expiring(client_id="c")

    with pytest.raises(oauth_state.StoreFullError):
        oauth_state.cleanup_and_store(grants, "g4", _expiring(client_id="c"))

    assert list(grants) == ["g1", "g2", "g3"]


async def test_login_saves_client_after_its_refresh_token(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving the client first would let that save's own pruning delete it."""
    saved: list[str] = []
    monkeypatch.setattr(oauth, "save_refresh_token", lambda token, entry: saved.append("token"))
    monkeypatch.setattr(oauth, "save_registered_client", lambda cid, entry: saved.append(cid))
    _seed_clients("c")
    oauth_state.registered_clients["c"]["token_endpoint_auth_method"] = "none"
    oauth_state.auth_codes["code"] = _expiring(
        user_id="u", client_id="c", redirect_uri=REDIRECT_URI
    )

    res = await client.post(
        "/oauth/token",
        data={"grant_type": "authorization_code", "code": "code", "redirect_uri": REDIRECT_URI},
    )

    assert res.status_code == 200
    assert saved == ["token", "c"]


async def test_full_sessions_evict_oldest(client: httpx.AsyncClient, small_cap: None) -> None:
    _seed_clients("c")
    for key in ("s1", "s2", "s3"):
        oauth_state.oauth_sessions[key] = _expiring(client_id="c")

    res = await _authorize(client, "c")

    assert res.status_code == 302
    assert len(oauth_state.oauth_sessions) == CAP
    assert list(oauth_state.oauth_sessions)[:2] == ["s2", "s3"]


async def test_register_limited_per_source(client: httpx.AsyncClient) -> None:
    for _ in range(10):
        assert (await _register(client, "203.0.113.1")).status_code == 201

    denied = await _register(client, "203.0.113.1")

    assert denied.status_code == 429
    assert int(denied.headers["retry-after"]) >= 1
    assert (await _register(client, "203.0.113.2")).status_code == 201


async def test_authorize_limited_per_source(client: httpx.AsyncClient) -> None:
    _seed_clients("c")
    for _ in range(30):
        assert (await _authorize(client, "c")).status_code == 302

    assert (await _authorize(client, "c")).status_code == 429


async def test_ipv6_sources_share_a_limit_per_64(client: httpx.AsyncClient) -> None:
    for i in range(10):
        assert (await _register(client, f"2001:db8:0:1::{i + 1:x}")).status_code == 201

    assert (await _register(client, "2001:db8:0:1:ffff::1")).status_code == 429
    assert (await _register(client, "2001:db8:0:2::1")).status_code == 201


async def test_kill_switch_disables_source_limits(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_module.settings, "mcp_rate_limit_disabled", True)
    _seed_clients("c")

    assert {(await _register(client)).status_code for _ in range(11)} == {201}
    assert {(await _authorize(client, "c")).status_code for _ in range(31)} == {302}


async def test_reloaded_clients_are_evicted_oldest_first(
    monkeypatch: pytest.MonkeyPatch, small_cap: None
) -> None:
    # The load puts clients with a live refresh token first, whatever their age.
    # The oldest sits mid-load so that neither load order nor its reverse evicts it.
    loaded = {
        cid: {"client_id": cid, "redirect_uris": [REDIRECT_URI], "created_at": created_at}
        for cid, created_at in (
            ("newest", "2026-03-01T00:00:00+00:00"),
            ("oldest", "2026-01-01T00:00:00+00:00"),
            ("middle", "2026-02-01T00:00:00+00:00"),
        )
    }
    monkeypatch.setattr(main, "load_refresh_tokens", dict)
    monkeypatch.setattr(main, "load_registered_clients", lambda: loaded)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.build_app()), base_url="http://test"
    ) as c:
        assert (await _register(c)).status_code == 201

    assert "oldest" not in oauth_state.registered_clients
    assert {"middle", "newest"} <= oauth_state.registered_clients.keys()
