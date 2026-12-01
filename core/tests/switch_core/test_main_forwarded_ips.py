"""A client's address is taken from `X-Forwarded-For` only when the request
comes from `FORWARDED_ALLOW_IPS`."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from starlette.types import Receive, Scope, Send

from switch_core.config import SwitchConfig
from switch_core.main import uvicorn_config


async def _client_address(scope: Scope, receive: Receive, send: Send) -> None:
    client = scope.get("client")
    body = (client[0] if client else "-").encode()
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": body})


# Whom switch-core believes X-Forwarded-For from, as the chart sets it.
CHART_TRUSTS = yaml.safe_load(
    (Path(__file__).parents[3] / "deploy/remote/helm/switch/values.yaml").read_text()
)["switchCore"]["forwardedAllowIps"]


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


# The gateway's pods and the ingress's, as an operator names them.
OPERATOR_TRUSTS = "10.0.0.0/24,10.1.0.0/24"
# A client's own claim (203.0.113.99), a hop that rewrote the source without
# writing the header (10.2.0.7), and the ingress (10.1.0.4), as the chart's
# gateway hands them on.
REWRITTEN = "203.0.113.99, 10.2.0.7, 10.1.0.4"


@pytest.mark.parametrize(
    "forwarded_for",
    [REWRITTEN, "198.51.100.9, 203.0.113.7, 10.1.0.4", "203.0.113.7"],
)
async def test_the_charts_default_believes_no_forwarded_address(
    forwarded_for: str,
) -> None:
    assert await _seen_as(CHART_TRUSTS, "10.0.0.5", forwarded_for) == "10.0.0.5"


@pytest.mark.parametrize(
    ("forwarded_for", "seen"),
    [
        # The ingress named the client after whatever it wrote.
        ("198.51.100.9, 203.0.113.7, 10.1.0.4", "203.0.113.7"),
        # A hop outside the named ranges is the client as far as anyone knows;
        # what was written to its left is not.
        (REWRITTEN, "10.2.0.7"),
        # The gateway image, which clients reach directly, sends only them.
        ("203.0.113.7", "203.0.113.7"),
    ],
)
async def test_the_operators_ranges_take_the_client_the_proxies_name(
    forwarded_for: str, seen: str
) -> None:
    assert await _seen_as(OPERATOR_TRUSTS, "10.0.0.5", forwarded_for) == seen


async def test_the_operators_ranges_do_not_take_a_public_callers_word() -> None:
    assert await _seen_as(OPERATOR_TRUSTS, "203.0.113.5") == "203.0.113.5"
