"""How the server's decision service names its default, read from its
`/health` for Settings → Message routing."""

from __future__ import annotations

import json

import httpx
import pytest

from switch_core.decision.server_info import (
    UNKNOWN,
    ServerDefaultInfo,
    ServerDefaultInfoReader,
    parse_health,
)
from switch_core.decision.settings import ServerDefault

_SERVER = ServerDefault(
    endpoint_url="http://decision.test/decide", api_key="k", endpoint_allowed=True
)
_HEALTH = {
    "ok": True,
    "backend": "open_model",
    "model": "open-235b",
    "backends": {
        "default": {
            "backend": "open_model",
            "model": "open-235b",
            "label": "  Open 235B (hosted)  ",
            "threshold": 0.89,
            "fallback": {"backend": "bedrock", "model": "haiku", "after_s": 2.0},
            "is_default": True,
        },
        "bedrock": {
            "backend": "bedrock",
            "model": "haiku",
            "label": "Claude Haiku (Bedrock)",
            "threshold": 0.65,
            "fallback": None,
        },
    },
}


def test_the_default_entry_names_the_model() -> None:
    assert parse_health(json.dumps(_HEALTH).encode()) == ServerDefaultInfo(
        label="Open 235B (hosted)", model="open-235b"
    )


def test_a_service_without_the_list_names_its_model_only() -> None:
    assert parse_health(b'{"ok": true, "model": "small"}') == ServerDefaultInfo(
        label=None, model="small"
    )


@pytest.mark.parametrize("body", [b"", b"[]", b"not json", b'{"model": 3}'])
def test_a_body_that_is_not_health_is_refused(body: bytes) -> None:
    with pytest.raises(ValueError):
        parse_health(body)


async def test_the_reader_caches_and_sends_the_server_key() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_HEALTH)

    reader = ServerDefaultInfoReader(
        server=_SERVER,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        cache_seconds=60,
    )
    first = await reader.read()
    second = await reader.read()

    assert first is second and first.model == "open-235b"
    [request] = seen
    assert str(request.url) == "http://decision.test/health"
    assert request.headers["authorization"] == "Bearer k"


async def test_an_unreadable_service_names_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "model server down"})

    reader = ServerDefaultInfoReader(
        server=_SERVER,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        cache_seconds=60,
    )

    assert await reader.read() == UNKNOWN
    assert "status 503" in caplog.text


async def test_no_server_default_reads_nothing() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing should be read")

    reader = ServerDefaultInfoReader(
        server=ServerDefault(endpoint_url=None, api_key=None, endpoint_allowed=True),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        cache_seconds=60,
    )

    assert await reader.read() == UNKNOWN
