"""Tests for lib.embeddings — the real OpenAI client over a mock transport."""

from __future__ import annotations

import json

import httpx
import pytest
from openai import OpenAI

from lib import embeddings
from lib.errors import InvalidInputError


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    recorded: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": "m",
                "data": [{"object": "embedding", "index": 0, "embedding": [0.25, 0.5]}],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
        )

    client = OpenAI(
        base_url="https://router.test/v1",
        api_key="test",
        http_client=httpx.Client(transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr(embeddings, "_client", lambda: client)
    return recorded


def test_embed_sends_text_and_returns_vector(requests: list[httpx.Request]) -> None:
    vector = embeddings.embed("today was hard")

    assert vector == [0.25, 0.5]
    [request] = requests
    assert request.url.path == "/v1/embeddings"
    body = json.loads(request.content)
    assert body["model"] == "openai/text-embedding-3-small"
    assert body["input"] == "today was hard"
    assert body["encoding_format"] == "float"


@pytest.mark.parametrize("text", ["", "  \n"])
def test_embed_rejects_blank_text_without_a_request(
    requests: list[httpx.Request], text: str
) -> None:
    with pytest.raises(InvalidInputError):
        embeddings.embed(text)

    assert requests == []
