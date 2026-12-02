"""Connecting Amplitude through the generic OAuth sign-in, in each region.

The shipped catalog entry and the adapter the server builds for it run on the
real gateway with cookie sign-in and Postgres; Amplitude's HTTP side is a
stand-in for each region (`fake_amplitude.py`), and Switch Console's listener
is played by following the redirect it would receive.
"""

from __future__ import annotations

import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.adapters.oauth import OAuthAdapter
from switch_core.connections.broker import Principal, ServiceBroker, ServiceError
from switch_core.connections.flows import ServiceFlows
from switch_core.connections.loader import CATALOG
from switch_core.connections.oauth_clients import LOOPBACK_CALLBACK_PATH
from switch_core.connections.registry import ClientRegistration, build_adapter
from switch_core.connections.sign_in_flows import SignInFlows
from switch_core.db.models import Agent, ServiceConnection, ServiceOAuthClient, User
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.gateway.service_connections import (
    router as service_connections_router,
)
from switch_core.gateway.service_flows import router as service_flows_router
from tests.conftest import TEST_KEYRING
from tests.switch_core.connections.fake_amplitude import (
    REGIONS,
    SCOPES,
    FakeAmplitude,
)
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    build_harness,
    cookies_for,
)

PUBLIC = "https://switch.example.com"
FLOWS = "/gateway/service-connections/amplitude/flows"
CALLBACK = f"{PUBLIC}{FLOWS}/callback"
PORT = 39231
LOOPBACK = [
    f"http://127.0.0.1:{port}{LOOPBACK_CALLBACK_PATH}"
    for port in (39231, 39232, 39233, 39234, 39235)
]
STORE = ServiceConnectionStore()


class World:
    def __init__(
        self, harness: Harness, amplitude: FakeAmplitude, broker: ServiceBroker
    ) -> None:
        self.harness = harness
        self.amplitude = amplitude
        self.broker = broker


def _world(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    public_url: str | None,
    amplitude: FakeAmplitude,
) -> World:
    """The server as `main` builds it for Amplitude: its adapter from the
    registry and the shipped catalog."""
    adapter = build_adapter(
        "amplitude",
        CATALOG["amplitude"].definition,
        github_app=None,
        oauth_client=None,
        http=amplitude.client(),
        registration=ClientRegistration(
            session_factory=session_factory,
            keyring=TEST_KEYRING,
            public_url=public_url,
            server_name="switch.local",
            redirects={},
        ),
    )
    assert isinstance(adapter, OAuthAdapter)
    broker = ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=CATALOG,
        adapters={"amplitude": adapter},
        organization_apps=None,
        disabled={},
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=public_url,
        allow_non_expiring_keys=False,
    )
    harness = build_harness(session_factory)
    harness.gateway_app.state.service_broker = broker
    harness.gateway_app.state.service_flows = ServiceFlows(
        public_url, {}, SignInFlows(session_factory, TEST_KEYRING)
    )
    harness.gateway_app.include_router(service_connections_router)
    harness.gateway_app.include_router(service_flows_router)
    return World(harness, amplitude, broker)


class Console:
    """Switch Console's side: its state, completion secret and listener port."""

    def __init__(self, client: httpx.AsyncClient, user: User) -> None:
        self.client = client
        self.user = user
        self.state = secrets.token_urlsafe(32)
        self.secret = secrets.token_urlsafe(32)

    async def start(self, region: str) -> httpx.Response:
        return await self.client.post(
            FLOWS,
            json={
                "port": PORT,
                "state": self.state,
                "completion_secret": self.secret,
                "choices": {"region": region},
            },
            cookies=cookies_for(self.user),
        )

    async def complete(self, code: str) -> httpx.Response:
        return await self.client.post(
            f"{FLOWS}/{self.state}/complete",
            json={"completion_secret": self.secret, "code": code},
            cookies=cookies_for(self.user),
        )


def _listener_code(url: str, state: str) -> str:
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == LOOPBACK[0]
    query = parse_qs(parts.query)
    assert query["state"] == [state]
    return query["code"][0]


async def _connect(world: World, console: Console, region: str) -> httpx.Response:
    started = await console.start(region)
    assert started.status_code == 200, started.text
    code = _listener_code(
        world.amplitude.authorize(started.json()["url"]), console.state
    )
    return await console.complete(code)


async def _connection(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> ServiceConnection | None:
    async with session_factory() as session:
        return await STORE.get_connection(session, user_id, "amplitude")


async def _due_for_renewal(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> None:
    async with session_factory() as session:
        connection = await STORE.get_connection(session, user_id, "amplitude")
        assert connection is not None
        values = json.loads(TEST_KEYRING.decrypt(connection.encrypted_secret))
        connection.encrypted_secret = TEST_KEYRING.encrypt(
            json.dumps({**values, "expires_at": time.time() + 60})
        )
        await session.commit()


async def _grant(session: AsyncSession, owner: User, account_id: str) -> Agent:
    agent = await add_agent(session, name="analyst", owner_id=owner.id)
    await STORE.save_grant(
        session,
        agent_id=agent.id,
        owner_id=owner.id,
        service="amplitude",
        access="write",
        tool_mode="deny",
        tools=[],
        resources={},
        account_id=account_id,
        created_by=owner.id,
    )
    await session.commit()
    return agent


def _account(region: str) -> str:
    return f"org-in-{region}:ada%40example.test"


class TestSignIn:
    @pytest.mark.parametrize("region", REGIONS)
    async def test_signs_in_in_the_region_picked_and_keeps_it(
        self, session_factory, region
    ) -> None:
        world = _world(session_factory, public_url=None, amplitude=FakeAmplitude())
        ada = await add_member(session_factory, "ada")
        at = world.amplitude[region]
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start(region)
            assert started.status_code == 200, started.text
            assert started.json()["mode"] == "loopback"
            url = started.json()["url"]
            assert url.startswith(f"https://mcp.{region}/authorize?")
            query = parse_qs(urlsplit(url).query)
            assert query["redirect_uri"] == [LOOPBACK[0]]
            assert query["resource"] == [f"https://mcp.{region}/mcp"]
            assert query["scope"] == [" ".join(SCOPES)]
            assert query["prompt"] == ["consent"]
            code = _listener_code(world.amplitude.authorize(url), console.state)
            completed = await console.complete(code)
            assert completed.status_code == 200, completed.text
            assert completed.json() == {
                "warning": None,
                "consent": "write",
                "account": "ada@example.test",
            }
        connection = await _connection(session_factory, ada.id)
        assert connection is not None
        assert (
            connection.choices,
            connection.method,
            connection.consent,
            connection.account_id,
            connection.external_identity,
            connection.granted_scopes,
        ) == (
            {"region": region},
            "oauth",
            "write",
            _account(region),
            "ada@example.test",
            SCOPES,
        )
        # A public client, registered in the picked region only.
        [registration] = at.registrations
        assert registration["redirect_uris"] == LOOPBACK
        assert registration["token_endpoint_auth_method"] == "none"
        async with session_factory() as session:
            [row] = await session.scalars(select(ServiceOAuthClient))
        assert (row.service, row.choice) == ("amplitude", region)
        assert connection.oauth_client_id == row.oauth_client_id
        assert all(
            not other.paths
            for name, other in world.amplitude.regions.items()
            if name != region
        )

    async def test_one_login_in_two_regions_is_two_accounts(
        self, session_factory
    ) -> None:
        world = _world(session_factory, public_url=None, amplitude=FakeAmplitude())
        ada = await add_member(session_factory, "ada")
        accounts = []
        async with world.harness.client() as client:
            for region in REGIONS:
                completed = await _connect(world, Console(client, ada), region)
                assert completed.status_code == 200, completed.text
                connection = await _connection(session_factory, ada.id)
                assert connection is not None
                accounts.append(connection.account_id)
        assert accounts == [_account(region) for region in REGIONS]
        # Each region registered a client of its own.
        assert [len(world.amplitude[r].registrations) for r in REGIONS] == [1, 1]

    async def test_a_region_amplitude_does_not_have_is_refused_before_amplitude(
        self, session_factory
    ) -> None:
        world = _world(session_factory, public_url=None, amplitude=FakeAmplitude())
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            refused = await Console(client, ada).start("example.com")
        assert refused.status_code == 422
        assert refused.json()["detail"].startswith("Amplitude region must be one of ")
        assert all(not region.paths for region in world.amplitude.regions.values())

    async def test_a_context_call_that_refuses_the_token_fails_the_connect(
        self, session_factory
    ) -> None:
        amplitude = FakeAmplitude()
        amplitude["amplitude.com"].context_takes_mcp_tokens = False
        world = _world(session_factory, public_url=None, amplitude=amplitude)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            refused = await _connect(world, Console(client, ada), "amplitude.com")
        assert refused.status_code == 400
        assert (
            refused.json()["detail"] == "Amplitude refused the sign-in. Connect again."
        )
        assert [
            path for path in amplitude["amplitude.com"].paths if "v1/context" in path
        ]
        assert await _connection(session_factory, ada.id) is None

    async def test_returns_through_core_where_the_server_has_a_public_address(
        self, session_factory
    ) -> None:
        world = _world(session_factory, public_url=PUBLIC, amplitude=FakeAmplitude())
        eu = world.amplitude["eu.amplitude.com"]
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start("eu.amplitude.com")
            assert started.status_code == 200, started.text
            assert (started.json()["mode"], started.json()["callback_url"]) == (
                "core",
                CALLBACK,
            )
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            assert left.status_code == 307
            cookie = f"switch_service_{console.state}"
            back = urlsplit(world.amplitude.authorize(left.headers["location"]))
            returned = await client.get(
                f"{back.path}?{back.query}", cookies={cookie: left.cookies[cookie]}
            )
            assert returned.status_code == 303
            code = _listener_code(returned.headers["location"], console.state)
            completed = await console.complete(code)
            assert completed.status_code == 200, completed.text
        [registration] = eu.registrations
        assert CALLBACK in registration["redirect_uris"]

    async def test_the_list_says_to_pick_a_region_before_signing_in(
        self, session_factory
    ) -> None:
        world = _world(session_factory, public_url=None, amplitude=FakeAmplitude())
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            entries = {
                entry["slug"]: entry
                for entry in (
                    await client.get(
                        "/gateway/service-connections", cookies=cookies_for(ada)
                    )
                ).json()["connections"]
            }
        [choice] = entries["amplitude"]["sign_in_choices"]
        assert (choice["name"], choice["label"], choice["choices"]) == (
            "region",
            "Amplitude region",
            list(REGIONS),
        )
        assert entries["amplitude"]["connectable"] is True


class TestUse:
    async def test_an_agent_gets_the_owners_token_and_the_mcp_server_in_its_region(
        self, session_factory
    ) -> None:
        world = _world(session_factory, public_url=None, amplitude=FakeAmplitude())
        ada = await add_member(session_factory, "ada")
        eu = world.amplitude["eu.amplitude.com"]
        async with world.harness.client() as client:
            completed = await _connect(world, Console(client, ada), "eu.amplitude.com")
            assert completed.status_code == 200, completed.text
        async with session_factory() as session:
            agent = await _grant(session, ada, _account("eu.amplitude.com"))
            [grant] = await world.broker.grants_for(
                session, agent, Principal.agent_key()
            )
            agent_id = agent.id
        assert grant["access"] == "write"
        assert grant["mcp_servers"] == [
            {
                "name": "amplitude",
                "url": "https://mcp.eu.amplitude.com/mcp",
                "headers": {"Authorization": "Bearer {token}"},
            }
        ]
        assert grant["skill"]["name"] == "amplitude"
        async with session_factory() as session:
            issued = await world.broker.issue(
                session, agent_id, Principal.agent_key(), "amplitude"
            )
        assert issued.token in eu.live_access
        assert issued.expires_at <= datetime.now(UTC) + timedelta(seconds=3600)

    @pytest.mark.parametrize("rotating", [True, False])
    async def test_refreshes_in_its_own_region(self, session_factory, rotating) -> None:
        amplitude = FakeAmplitude()
        us = amplitude["amplitude.com"]
        us.rotating = rotating
        world = _world(session_factory, public_url=None, amplitude=amplitude)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            completed = await _connect(world, Console(client, ada), "amplitude.com")
            assert completed.status_code == 200, completed.text
        for _ in range(2):
            await _due_for_renewal(session_factory, ada.id)
            async with session_factory() as session:
                token = await world.broker.connection_access_token(
                    session, ada.id, "amplitude"
                )
            assert token in us.live_access
        refreshes = [
            form for form in us.token_requests if form["grant_type"] == "refresh_token"
        ]
        assert len(refreshes) == 2
        assert (refreshes[0]["refresh_token"] == refreshes[1]["refresh_token"]) is (
            not rotating
        )
        assert all(
            form["resource"] == "https://mcp.amplitude.com/mcp" for form in refreshes
        )
        assert amplitude["eu.amplitude.com"].paths == []

    async def test_a_token_that_outlives_the_hour_is_not_handed_to_agents(
        self, session_factory
    ) -> None:
        amplitude = FakeAmplitude()
        amplitude["amplitude.com"].lifetime = 2 * 3600
        world = _world(session_factory, public_url=None, amplitude=amplitude)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            completed = await _connect(world, Console(client, ada), "amplitude.com")
            assert completed.status_code == 200, completed.text
        async with session_factory() as session:
            agent = await _grant(session, ada, _account("amplitude.com"))
            agent_id = agent.id
        async with session_factory() as session:
            with pytest.raises(ServiceError) as withheld:
                await world.broker.issue(
                    session, agent_id, Principal.agent_key(), "amplitude"
                )
        assert "lasts longer than" in str(withheld.value)


class TestDisconnect:
    async def test_disconnecting_revokes_the_sign_in_in_its_region(
        self, session_factory
    ) -> None:
        world = _world(session_factory, public_url=None, amplitude=FakeAmplitude())
        ada = await add_member(session_factory, "ada")
        eu = world.amplitude["eu.amplitude.com"]
        async with world.harness.client() as client:
            completed = await _connect(world, Console(client, ada), "eu.amplitude.com")
            assert completed.status_code == 200, completed.text
            [refresh_token] = eu.live_refresh
            removed = await client.delete(
                "/gateway/service-connections/amplitude", cookies=cookies_for(ada)
            )
        assert removed.status_code == 200, removed.text
        assert removed.json()["warning"] is None
        [revocation] = eu.revocations
        assert (revocation["token"], revocation["token_type_hint"]) == (
            refresh_token,
            "refresh_token",
        )
        assert eu.live_refresh == {} and eu.live_access == {}
        assert await _connection(session_factory, ada.id) is None

    async def test_a_revocation_amplitude_refuses_is_said_and_the_connection_goes(
        self, session_factory
    ) -> None:
        amplitude = FakeAmplitude()
        us = amplitude["amplitude.com"]
        us.revocation_needs_secret = True
        world = _world(session_factory, public_url=None, amplitude=amplitude)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            completed = await _connect(world, Console(client, ada), "amplitude.com")
            assert completed.status_code == 200, completed.text
            removed = await client.delete(
                "/gateway/service-connections/amplitude", cookies=cookies_for(ada)
            )
        assert removed.status_code == 200, removed.text
        assert removed.json()["warning"] == (
            "Amplitude could not revoke the sign-in. Revoke it in your Amplitude settings."
        )
        assert us.live_refresh != {}
        assert await _connection(session_factory, ada.id) is None
