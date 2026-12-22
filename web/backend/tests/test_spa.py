"""Regression tests for SEC-002: the SPA catch-all must stay inside static/.

``serve_spa`` only gets registered when ``web/backend/static/`` exists
(the Docker image copies the built frontend there), which it doesn't in
this test environment. So these tests create it for real, next to
``main.py``, for the duration of the test, then reload ``main`` to pick
it up — and tear it back down afterwards so other test runs see a clean
tree.
"""

from __future__ import annotations

import importlib
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main as main_module

_BACKEND_DIR = Path(main_module.__file__).resolve().parent
_STATIC_DIR = _BACKEND_DIR / "static"
_SECRET_FILE = _BACKEND_DIR / "secret.txt"
_CSP = "default-src 'self'; connect-src 'self' https://api.test"


@pytest.fixture
def spa_client() -> Iterator[TestClient]:
    (_STATIC_DIR / "assets").mkdir(parents=True)
    (_STATIC_DIR / "index.html").write_text("<html>index</html>")
    (_STATIC_DIR / "csp.txt").write_text(_CSP)
    _SECRET_FILE.write_text("TOP SECRET")
    try:
        importlib.reload(main_module)
        yield TestClient(main_module.app)
    finally:
        shutil.rmtree(_STATIC_DIR, ignore_errors=True)
        _SECRET_FILE.unlink(missing_ok=True)
        importlib.reload(main_module)


@pytest.mark.parametrize(
    "path",
    ["/..%2Fsecret.txt", "/%2e%2e/secret.txt", "/%2e%2e%2fsecret.txt"],
)
def test_percent_encoded_traversal_falls_back_to_index(
    spa_client: TestClient, path: str
) -> None:
    res = spa_client.get(path)
    assert res.status_code == 200
    assert res.text == "<html>index</html>"
    assert "TOP SECRET" not in res.text


def test_absolute_path_variant_falls_back_to_index(spa_client: TestClient) -> None:
    # TestClient/httpx normalise "//" away, so drive a raw ASGI scope instead.
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "path": f"//{_SECRET_FILE.name}",
        "raw_path": f"//{_SECRET_FILE.name}".encode(),
        "headers": [],
        "query_string": b"",
        "http_version": "1.1",
        "scheme": "http",
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
        "root_path": "",
        "state": {},
    }

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    messages: list[dict[str, object]] = []

    async def send(message: dict[str, object]) -> None:
        messages.append(message)

    import anyio

    anyio.run(main_module.app, scope, receive, send)

    body = b"".join(m["body"] for m in messages if m["type"] == "http.response.body")
    assert b"TOP SECRET" not in body


def test_real_asset_is_still_served(spa_client: TestClient) -> None:
    res = spa_client.get("/index.html")
    assert res.status_code == 200
    assert res.text == "<html>index</html>"


def test_app_pages_send_the_built_policy_and_docs_do_not(
    spa_client: TestClient,
) -> None:
    assert spa_client.get("/patterns").headers["content-security-policy"] == _CSP
    assert spa_client.get("/docs").headers["content-security-policy"] != _CSP
