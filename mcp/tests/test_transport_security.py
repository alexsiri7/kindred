"""The server must not start on Railway without DNS-rebinding protection (#168)."""

from __future__ import annotations

import pytest

from main import _transport_security
from settings import Settings


@pytest.mark.parametrize(("environment", "hosts"), [("production", ""), ("staging", " , ")])
def test_railway_without_allowed_hosts_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch, environment: str, hosts: str
) -> None:
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", environment)
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", hosts)
    with pytest.raises(RuntimeError, match="MCP_ALLOWED_HOSTS"):
        _transport_security(Settings())


def test_railway_with_allowed_hosts_enables_protection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "a.example.com, b.example.com")
    security = _transport_security(Settings())
    assert security.enable_dns_rebinding_protection
    assert security.allowed_hosts == ["a.example.com", "b.example.com"]


def test_outside_railway_empty_allowed_hosts_still_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "")
    assert not _transport_security(Settings()).enable_dns_rebinding_protection
