"""Regression tests for Settings env-var parsing."""

from __future__ import annotations

import pytest

from settings import Settings


def test_mcp_allowed_hosts_accepts_single_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "only.example.com")

    loaded = Settings(_env_file=None)

    assert loaded.mcp_allowed_hosts == "only.example.com"


def test_mcp_allowed_hosts_default_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_ALLOWED_HOSTS", raising=False)

    loaded = Settings(_env_file=None)

    assert loaded.mcp_allowed_hosts == ""


@pytest.mark.parametrize(
    ("env_var", "field"),
    [
        ("MCP_BASE_URL", "mcp_base_url"),
        ("SECRET_KEY", "secret_key"),
        ("SUPABASE_ANON_KEY", "supabase_anon_key"),
        ("SUPABASE_JWT_SECRET", "supabase_jwt_secret"),
    ],
)
def test_oauth_settings_round_trip(
    monkeypatch: pytest.MonkeyPatch, env_var: str, field: str
) -> None:
    monkeypatch.setenv(env_var, f"value-for-{field}")

    loaded = Settings(_env_file=None)

    assert getattr(loaded, field) == f"value-for-{field}"


@pytest.mark.parametrize(
    "field",
    ["mcp_base_url", "secret_key", "supabase_anon_key", "supabase_jwt_secret"],
)
def test_oauth_settings_default_empty(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    for env_var in (
        "MCP_BASE_URL",
        "SECRET_KEY",
        "SUPABASE_ANON_KEY",
        "SUPABASE_JWT_SECRET",
    ):
        monkeypatch.delenv(env_var, raising=False)

    loaded = Settings(_env_file=None)

    assert getattr(loaded, field) == ""
