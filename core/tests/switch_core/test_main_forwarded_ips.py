"""A client's address is taken from `X-Forwarded-For` only when the request
comes from `FORWARDED_ALLOW_IPS`."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx
import pytest
from starlette.types import Receive, Scope, Send

from switch_core.config import SwitchConfig
from switch_core.main import uvicorn_config


async def _client_address(scope: Scope, receive: Receive, send: Send) -> None:
    client = scope.get("client")
    body = (client[0] if client else "-").encode()
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": body})


def _config(forwarded_allow_ips: str) -> SimpleNamespace:
    return SimpleNamespace(
        server_host="127.0.0.1",
        server_port=0,
        forwarded_allow_ips=forwarded_allow_ips,
    )


async def _seen_as(
    forwarded_allow_ips: str, peer: str, forwarded_for: str = "198.51.100.9"
) -> str:
    config = uvicorn_config(_client_address, _config(forwarded_allow_ips))  # type: ignore[arg-type]
    config.load()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=config.loaded_app, client=(peer, 5000)),
        base_url="http://test",
    ) as client:
        response = await client.get("/", headers={"X-Forwarded-For": forwarded_for})
    return response.text


@pytest.mark.parametrize(
    ("allowed", "peer", "seen"),
    [
        ("127.0.0.1", "127.0.0.1", "198.51.100.9"),
        ("127.0.0.1", "203.0.113.5", "203.0.113.5"),
        ("10.0.0.0/8", "10.1.2.3", "198.51.100.9"),
        ("10.0.0.0/8, 192.0.2.1", "192.0.2.1", "198.51.100.9"),
        ("10.0.0.0/8", "203.0.113.5", "203.0.113.5"),
    ],
)
async def test_only_the_trusted_proxy_names_the_client(
    allowed: str, peer: str, seen: str
) -> None:
    assert await _seen_as(allowed, peer) == seen


def test_trusting_everyone_is_warned_about(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="switch_core.main")
    uvicorn_config(_client_address, _config("10.0.0.0/8, *"))  # type: ignore[arg-type]
    assert "can be forged" in caplog.text


def test_the_default_trusts_only_this_host() -> None:
    assert SwitchConfig.model_fields["forwarded_allow_ips"].default == "127.0.0.1"


@pytest.mark.parametrize(
    ("forwarded_for", "seen"),
    [
        # The gateway appended the address that reached it to what the
        # client wrote: the client's own entry, on the left, is not believed.
        ("192.0.2.66, 198.51.100.9", "198.51.100.9"),
        # An outer proxy in a trusted range appended its client, then the
        # gateway appended the outer proxy: the trusted hop is stepped over.
        ("192.0.2.66, 198.51.100.9, 10.4.0.2", "198.51.100.9"),
    ],
)
async def test_the_client_is_the_right_most_address_not_trusted(
    forwarded_for: str, seen: str
) -> None:
    assert await _seen_as("10.0.0.0/8", "10.1.2.3", forwarded_for) == seen


def test_naming_no_proxy_is_said_once_at_start_up(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="switch_core.main")
    uvicorn_config(_client_address, _config("127.0.0.1"))  # type: ignore[arg-type]
    assert "FORWARDED_ALLOW_IPS names no proxy" in caplog.text
    assert "per-email limits" in caplog.text

    caplog.clear()
    uvicorn_config(_client_address, _config("10.0.0.0/8"))  # type: ignore[arg-type]
    assert "names no proxy" not in caplog.text
