"""The outbound policy, and the client that connects only where it allows."""

from __future__ import annotations

import asyncio
import socket
import ssl
import time
from collections.abc import AsyncIterator
from typing import Any

import httpcore
import httpx
import pytest
import pytest_asyncio
from aiohttp import web

from switch_core.config import SwitchConfig
from switch_core.outbound import (
    GuardedAsyncClient,
    OutboundHostUnresolved,
    OutboundPolicy,
    OutboundURLRefused,
    _GuardedNetworkBackend,
    guarded_async_client,
    guarded_transport,
)

_NOTHING_ALLOWED = OutboundPolicy.parse("")


class TestParsing:
    def test_hostnames_and_networks(self) -> None:
        policy = OutboundPolicy.parse(" Mattermost , 10.0.0.0/8,, fd00::/8 ")
        assert policy.allowed_hostnames == frozenset({"mattermost"})
        assert [str(n) for n in policy.allowed_networks] == ["10.0.0.0/8", "fd00::/8"]

    def test_a_compose_service_name_with_an_underscore(self) -> None:
        policy = OutboundPolicy.parse("my_mattermost")
        assert policy.allowed_hostnames == frozenset({"my_mattermost"})

    @pytest.mark.parametrize("entry", ["http://mattermost", "bad host", "-x"])
    def test_anything_else_is_refused(self, entry: str) -> None:
        with pytest.raises(ValueError, match="OUTBOUND_ALLOWED_PRIVATE_HOSTS"):
            OutboundPolicy.parse(entry)

    def test_the_setting_is_checked_at_startup(self) -> None:
        with pytest.raises(ValueError, match="OUTBOUND_ALLOWED_PRIVATE_HOSTS"):
            SwitchConfig(  # type: ignore[call-arg]
                db_host="db",
                db_port="5432",
                db_user="postgres",
                db_name="switch",
                db_password="placeholder",  # gitleaks:allow
                id_server_name="switch.local",
                agent_registration_token="token",
                secret_keys="test:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
                gateway_admin_email="admin@example.com",
                gateway_admin_password="placeholder",  # gitleaks:allow
                outbound_allowed_private_hosts="not a host",
            )


def _resolving_to(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> None:
    async def _getaddrinfo(self: Any, host: str, port: int, **_: Any) -> list[Any]:
        return [
            (
                socket.AF_INET6 if ":" in a else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (a, port),
            )
            for a in addresses
        ]

    monkeypatch.setattr("asyncio.base_events.BaseEventLoop.getaddrinfo", _getaddrinfo)


class TestWhatMayBeReached:
    async def test_a_public_address(self) -> None:
        assert await _NOTHING_ALLOWED.resolve("93.184.215.14", 443) == ["93.184.215.14"]

    @pytest.mark.parametrize(
        "address",
        [
            "127.0.0.1",
            "10.1.2.3",
            "192.168.0.1",
            "100.64.0.1",
            "::1",
            "::ffff:127.0.0.1",
            "0.0.0.0",
        ],
    )
    async def test_a_private_address_is_refused(self, address: str) -> None:
        with pytest.raises(OutboundURLRefused, match="not a public address"):
            await _NOTHING_ALLOWED.resolve(address, 80)

    async def test_a_listed_network(self) -> None:
        policy = OutboundPolicy.parse("10.0.0.0/8")
        assert await policy.resolve("10.1.2.3", 80) == ["10.1.2.3"]

    async def test_a_listed_hostname_whatever_it_resolves_to(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _resolving_to(monkeypatch, "10.9.9.9")
        policy = OutboundPolicy.parse("mattermost")
        assert await policy.resolve("Mattermost", 8065) == ["10.9.9.9"]

    async def test_a_public_name_pointing_at_a_private_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _resolving_to(monkeypatch, "10.9.9.9")
        with pytest.raises(OutboundURLRefused, match="10.9.9.9"):
            await _NOTHING_ALLOWED.resolve("innocent.example.com", 443)

    async def test_one_private_address_among_public_ones_refuses_the_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _resolving_to(monkeypatch, "93.184.215.14", "127.0.0.1")
        with pytest.raises(OutboundURLRefused):
            await _NOTHING_ALLOWED.resolve("mixed.example.com", 443)

    @pytest.mark.parametrize(
        "address",
        [
            "169.254.169.254",
            "fd00:ec2::254",
            "100.100.100.200",
            "64:ff9b::169.254.169.254",
            "64:ff9b::127.0.0.1",
            "64:ff9b:1::10.0.0.1",
            "::ffff:0:169.254.169.254",
        ],
    )
    async def test_metadata_is_refused_even_when_listed(self, address: str) -> None:
        policy = OutboundPolicy.parse("169.254.0.0/16,fd00::/8,100.64.0.0/10")
        with pytest.raises(OutboundURLRefused, match="metadata"):
            await policy.resolve(address, 80)

    @pytest.mark.parametrize(
        "address",
        [
            "192.88.99.1",
            "2001::1",
            "2001:2::1",
            "2001:10::1",
            "2001:20::1",
            "2001:db8::1",
            "2002:c0a8:101::1",
        ],
    )
    async def test_special_purpose_non_public_addresses_are_refused(
        self, address: str
    ) -> None:
        with pytest.raises(OutboundURLRefused):
            await _NOTHING_ALLOWED.resolve(address, 443)

    async def test_a_name_that_does_not_resolve(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _getaddrinfo(self: Any, host: str, port: int, **_: Any) -> list[Any]:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

        monkeypatch.setattr(
            "asyncio.base_events.BaseEventLoop.getaddrinfo", _getaddrinfo
        )
        with pytest.raises(OutboundHostUnresolved, match="does not resolve"):
            await _NOTHING_ALLOWED.resolve("missing.example.com", 443)

    async def test_the_gcp_metadata_name_is_refused(self) -> None:
        policy = OutboundPolicy.parse("metadata.google.internal")
        with pytest.raises(OutboundURLRefused, match="metadata"):
            await policy.resolve("metadata.google.internal", 80)


class TestCheckingAURL:
    @pytest.mark.parametrize(
        "url", ["file:///etc/passwd", "gopher://example.com", "example.com/path"]
    )
    async def test_other_schemes_are_refused(self, url: str) -> None:
        with pytest.raises(OutboundURLRefused, match="must use"):
            await _NOTHING_ALLOWED.check_url(url)

    async def test_a_url_with_no_host_is_refused(self) -> None:
        with pytest.raises(OutboundURLRefused, match="no host"):
            await _NOTHING_ALLOWED.check_url("https://")

    async def test_a_private_host_is_refused(self) -> None:
        with pytest.raises(OutboundURLRefused):
            await _NOTHING_ALLOWED.check_url("http://127.0.0.1:8065/")


@pytest_asyncio.fixture
async def local_server() -> AsyncIterator[int]:
    async def ok(_: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def bounce(request: web.Request) -> web.Response:
        port = request.url.port
        raise web.HTTPFound(f"http://127.0.0.1:{port}/ok")

    app = web.Application()
    app.router.add_get("/ok", ok)
    app.router.add_get("/bounce", bounce)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    try:
        yield port
    finally:
        await runner.cleanup()


class TestTheGuardedClient:
    async def test_it_keeps_httpxs_pool_limits(self) -> None:
        """Not httpcore's bare defaults of 10 connections kept idle forever."""
        async with guarded_async_client(_NOTHING_ALLOWED) as client:
            pool = client._transport._pool  # type: ignore[attr-defined]
            assert pool._max_connections == 100
            assert pool._max_keepalive_connections == 20
            assert pool._keepalive_expiry == 5.0

    async def test_a_refused_address_is_never_connected_to(
        self, local_server: int
    ) -> None:
        async with guarded_async_client(_NOTHING_ALLOWED) as client:
            with pytest.raises(OutboundURLRefused):
                await client.get(f"http://127.0.0.1:{local_server}/ok")

    async def test_an_allowed_address_is_reached(self, local_server: int) -> None:
        # Also what proves the client's connections still go through the pool
        # `guarded_async_client` replaces; see the note there.
        policy = OutboundPolicy.parse("127.0.0.1/32")
        async with guarded_async_client(policy) as client:
            response = await client.get(f"http://127.0.0.1:{local_server}/ok")
        assert response.text == "ok"

    async def test_a_redirect_to_a_refused_address_is_not_followed_there(
        self, local_server: int
    ) -> None:
        # `localhost` is allowed by name; the redirect names 127.0.0.1, which is
        # not, so the second connection is refused.
        policy = OutboundPolicy.parse("localhost")
        async with guarded_async_client(policy, follow_redirects=True) as client:
            with pytest.raises(OutboundURLRefused):
                await client.get(f"http://localhost:{local_server}/bounce")

    async def test_proxy_settings_in_the_environment_are_ignored(
        self, local_server: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Through a proxy the address checked would be the proxy's.
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
        monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
        policy = OutboundPolicy.parse("127.0.0.1/32")
        async with guarded_async_client(policy) as client:
            response = await client.get(f"http://127.0.0.1:{local_server}/ok")
        assert response.status_code == httpx.codes.OK

    @pytest.mark.parametrize("verify", [True, False])
    async def test_it_says_what_it_is_held_to(self, verify: bool) -> None:
        policy = OutboundPolicy.parse("10.0.0.0/8")
        async with guarded_async_client(policy, verify=verify) as client:
            assert isinstance(client, GuardedAsyncClient)
            assert client.policy is policy
            assert client.verify is verify
            with pytest.raises(AttributeError):
                client.policy = _NOTHING_ALLOWED  # type: ignore[misc]

    async def test_it_verifies_tls_unless_told_not_to(self) -> None:
        async with guarded_async_client(_NOTHING_ALLOWED) as client:
            assert client.verify is True

    async def test_clients_share_one_tls_context_per_setting(self) -> None:
        """Building a context reads the CA bundle, so a client per agent must
        not build one each."""
        async with (
            guarded_async_client(_NOTHING_ALLOWED) as first,
            guarded_async_client(OutboundPolicy.parse("10.0.0.0/8")) as second,
            guarded_async_client(_NOTHING_ALLOWED, verify=False) as unverified,
        ):
            contexts = [
                client._transport._pool._ssl_context  # type: ignore[attr-defined]
                for client in (first, second, unverified)
            ]
        assert contexts[0] is contexts[1]
        assert contexts[0].verify_mode is ssl.CERT_REQUIRED
        assert contexts[0].check_hostname is True
        assert contexts[2] is not contexts[0]
        assert contexts[2].verify_mode is ssl.CERT_NONE

    async def test_making_many_clients_builds_no_tls_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with guarded_async_client(_NOTHING_ALLOWED):
            pass

        def refuse(*args: Any, **kwargs: Any) -> ssl.SSLContext:
            raise AssertionError("a TLS context was built for a client")

        monkeypatch.setattr(ssl, "create_default_context", refuse)
        for _ in range(50):
            client = guarded_async_client(_NOTHING_ALLOWED)
            await client.aclose()

    @pytest.mark.parametrize(
        "option",
        [
            {"transport": httpx.MockTransport(lambda request: httpx.Response(200))},
            {"mounts": {"all://": httpx.AsyncHTTPTransport()}},
            {"proxy": "http://proxy.invalid:3128"},
            {"trust_env": True},
            {"trust_env": False},
        ],
        ids=["transport", "mounts", "proxy", "trust_env", "trust_env-false"],
    )
    @pytest.mark.parametrize("build", [GuardedAsyncClient, guarded_async_client])
    def test_it_refuses_options_that_route_around_the_policy(
        self, build: Any, option: dict[str, Any]
    ) -> None:
        with pytest.raises(TypeError, match=f"cannot take {next(iter(option))}"):
            build(_NOTHING_ALLOWED, verify=True, **option)


class TestTheGuardedTransport:
    async def test_a_refused_address_is_never_connected_to(
        self, local_server: int
    ) -> None:
        transport = guarded_transport(_NOTHING_ALLOWED)
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(OutboundURLRefused):
                await client.get(f"http://127.0.0.1:{local_server}/ok")

    async def test_an_allowed_address_is_reached(self, local_server: int) -> None:
        transport = guarded_transport(OutboundPolicy.parse("127.0.0.1/32"))
        async with httpx.AsyncClient(transport=transport) as client:
            response = await client.get(f"http://127.0.0.1:{local_server}/ok")
        assert response.text == "ok"


class _HangingConnects(httpcore.AsyncNetworkBackend):
    """Each connect waits out the timeout it is given, then times out."""

    def __init__(self) -> None:
        self.given: list[float | None] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        self.given.append(timeout)
        await asyncio.sleep(timeout or 0)
        raise httpcore.ConnectTimeout(f"{host} did not answer")


class TestConnectingToANameWithSeveralAddresses:
    async def test_the_timeout_bounds_the_whole_connect_not_each_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Three unreachable addresses and a 0.3 s timeout give up in about
        0.3 s, not 0.9 s."""
        policy = OutboundPolicy.parse("10.0.0.0/8")

        async def three(self: OutboundPolicy, host: str, port: int) -> list[str]:
            return ["10.0.0.1", "10.0.0.2", "10.0.0.3"]

        monkeypatch.setattr(OutboundPolicy, "resolve", three)
        backend = _GuardedNetworkBackend(policy)
        hanging = _HangingConnects()
        backend._inner = hanging  # type: ignore[assignment]

        started = time.monotonic()
        with pytest.raises(httpcore.ConnectTimeout):
            await backend.connect_tcp("members.example.test", 443, timeout=0.3)

        assert time.monotonic() - started < 0.6
        assert sum(given or 0 for given in hanging.given) <= 0.3 + 0.05
