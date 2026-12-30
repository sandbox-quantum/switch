"""A request whose headers are not valid UTF-8 is refused, not crashed on.

Anyone can send any bytes in a header. An `Authorization` header with bytes
that are not UTF-8 used to raise `UnicodeDecodeError` in the middleware, so
the caller got a 500 and the server logged an unhandled error for what is an
ordinary bad credential.
"""

from __future__ import annotations

from typing import Any

import pytest

from switch_core.bridges.agent.api_key_cache import ApiKeyCache
from switch_core.bridges.agent.auth import BearerAuthMiddleware, _header_text
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.api_key_store import ApiKeyStore


async def _never(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("a header that is no credential needs no lookup")


def _middleware() -> tuple[BearerAuthMiddleware, list[str]]:
    reached: list[str] = []

    async def _app(scope: Any, receive: Any, send: Any) -> None:
        reached.append(scope["path"])

    middleware = BearerAuthMiddleware(
        _app,
        agent_store=AgentStore(),
        api_key_store=ApiKeyStore(),
        api_key_cache=ApiKeyCache(ttl_seconds=5, max_entries=8),
        session_factory=_never,  # type: ignore[arg-type]
    )
    return middleware, reached


async def _status_of(middleware: BearerAuthMiddleware, authorization: bytes) -> int:
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(b"authorization", authorization)],
    }
    await middleware(scope, receive, send)
    return int(sent[0]["status"])


@pytest.mark.parametrize(
    "authorization",
    [
        b"Bearer\xff\xa0not-a-token",
        b"Bearer \xff\xa0not-a-token",
        b"\xff\xfe",
    ],
)
async def test_an_authorization_header_that_is_not_utf8_is_refused_with_401(
    authorization: bytes,
) -> None:
    middleware, reached = _middleware()

    assert await _status_of(middleware, authorization) == 401
    assert reached == []


def test_any_header_bytes_read_as_text() -> None:
    assert _header_text(b"Bearer abc") == "Bearer abc"
    assert _header_text(b"\xff\xa0") == "\xff\xa0"
