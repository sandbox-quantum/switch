"""Custom connectors through the gateway and the broker, against Postgres.

The broker is the management harness's, with custom connectors installed;
only the network is faked: the MCP server is an in-memory FastMCP server
behind the patched transport, and Core's HTTP client answers from a table.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastmcp import FastMCP
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import outbound
from switch_core.connections.adapters import (
    ConnectionSecret,
    ServiceAdapterError,
    oauth,
)
from switch_core.connections.broker import (
    KEY_CONSENT,
    Principal,
    ServiceBroker,
    ServiceError,
)
from switch_core.connections.custom import CustomConnectors, keyless_secret
from switch_core.connections.flows import ServiceFlows
from switch_core.connections.loader import CATALOG
from switch_core.connections.registry import ClientRegistration
from switch_core.connections.sign_in_flows import SignInFlows
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    CustomConnector,
    ServiceConnection,
    ServiceGrant,
    ServiceOAuthClient,
    Tenant,
    User,
)
from switch_core.db.stores.custom_connector_store import CustomConnectorStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.gateway.custom_connectors import _tools_refusal
from switch_core.gateway.custom_connectors import router as custom_router
from switch_core.gateway.service_connections import (
    router as service_connections_router,
)
from switch_core.outbound import GuardedAsyncClient, OutboundPolicy
from switch_core.tenant_context import tenant_scope
from tests.conftest import TEST_KEYRING
from tests.switch_core.connections.fake_vendor import (
    ISSUER,
    MCP_URL,
    SITE,
    FakeOAuthServer,
)
from tests.switch_core.connections.service_harness import STORE
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.management.harness import (
    Harness,
    add_admin,
    add_member,
    build_harness,
    cookies_for,
)

URL = "https://mcp.example.com/mcp"
PUBLIC_URL = "https://switch.example.com"
KEY = "synthetic-key-value"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG).decode()


class World:
    def __init__(
        self, harness: Harness, broker: ServiceBroker, vendor: FakeOAuthServer
    ) -> None:
        self.harness = harness
        self.broker = broker
        self.vendor = vendor
        self.mcp_headers: list[dict[str, str]] = []

    async def call(
        self, method: str, path: str, user: User, body: Any = None
    ) -> httpx.Response:
        async with self.harness.client() as client:
            return await client.request(
                method, f"/gateway{path}", json=body, cookies=cookies_for(user)
            )


def _mcp_server() -> FastMCP:
    server = FastMCP("custom-test")

    @server.tool(annotations={"readOnlyHint": True})
    def search(query: str) -> str:
        """Search things."""
        return query

    @server.tool
    def create(name: str) -> str:
        """Create a thing."""
        return name

    return server


def _network(request: httpx.Request) -> httpx.Response:
    if request.method == "POST" and str(request.url) == URL:
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"instructions": "Example tools.\n\nCall search first."},
            },
        )
    if str(request.url) == "https://mcp.example.com/favicon.ico":
        return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
    return httpx.Response(404)


def _plain_broker(session_factory: async_sessionmaker[AsyncSession]) -> ServiceBroker:
    """A broker as a Core process with `custom_connectors` off holds it."""
    return ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=CATALOG,
        adapters={},
        organization_apps=None,
        disabled={},
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=PUBLIC_URL,
        allow_non_expiring_keys=False,
    )


def _broker(session_factory: async_sessionmaker[AsyncSession]) -> ServiceBroker:
    """A broker as one Core process holds it, with its own copy of the
    custom connectors."""
    broker = _plain_broker(session_factory)
    broker.use_custom_connectors(
        CustomConnectors(
            session_factory=session_factory,
            http=GuardedAsyncClient(OutboundPolicy.parse(""), verify=True),
            registration=ClientRegistration(
                session_factory=session_factory,
                keyring=TEST_KEYRING,
                public_url=PUBLIC_URL,
                server_name="Switch",
            ),
        )
    )
    return broker


@pytest.fixture
def world(session_factory, monkeypatch) -> World:
    # A server that signs in is the fake OAuth vendor's, at its own site.
    vendor = FakeOAuthServer()
    monkeypatch.setattr(
        outbound,
        "guarded_transport",
        lambda policy, **_: httpx.MockTransport(
            lambda request: (
                vendor.handle(request)
                if request.url.host.endswith(SITE)
                else _network(request)
            )
        ),
    )
    harness = build_harness(session_factory)
    broker = _broker(session_factory)
    harness.gateway_app.include_router(service_connections_router)
    harness.gateway_app.include_router(custom_router)
    harness.gateway_app.state.service_broker = broker
    harness.gateway_app.state.service_flows = ServiceFlows(
        PUBLIC_URL, {}, SignInFlows(session_factory, TEST_KEYRING), "auto", frozenset()
    )
    w = World(harness, broker, vendor)

    def transport(url, *, headers, httpx_client_factory):
        w.mcp_headers.append(headers)
        if headers.get("X-Api-Key", KEY).removeprefix("Token ") != KEY:
            request = httpx.Request("POST", url)
            raise httpx.HTTPStatusError(
                "refused",
                request=request,
                response=httpx.Response(401, request=request),
            )
        return _mcp_server()

    monkeypatch.setattr(oauth, "StreamableHttpTransport", transport)
    return w


def _body(**overrides: Any) -> dict[str, Any]:
    return {
        "url": URL,
        "name": "Example",
        "description": "Example tools.",
        "category": "Productivity",
        "auth_type": "none",
        "audience": "personal",
        "links": None,
        "icon_data_url": None,
        **overrides,
    }


async def _listed(w: World, user: User) -> dict[str, dict[str, Any]]:
    response = await w.call("GET", "/service-connections", user)
    assert response.status_code == 200, response.text
    return {
        item["slug"]: item for item in response.json()["connections"] if item["custom"]
    }


async def _grant(
    session_factory: async_sessionmaker[AsyncSession],
    broker: ServiceBroker,
    owner: User,
    slug: str,
) -> Agent:
    async with session_factory() as session:
        agent = await add_agent(session, name="planner", owner_id=owner.id)
        await session.commit()
    async with session_factory() as session:
        loaded = await session.get(Agent, agent.id)
        assert loaded is not None
        await broker.set_grant(
            session,
            agent=loaded,
            actor_id=owner.id,
            service=slug,
            access=None,
            tool_mode=None,
            tools=None,
            resources={},
        )
    return agent


async def _servers(
    session_factory: async_sessionmaker[AsyncSession],
    broker: ServiceBroker,
    agent_id: str,
) -> list[dict[str, Any]]:
    async with session_factory() as session:
        agent = await session.get(Agent, agent_id)
        assert agent is not None
        grants = await broker.grants_for(session, agent, Principal.agent_key())
    return [server for grant in grants for server in grant["mcp_servers"]]


async def _count(session_factory, model, slug: str) -> int:
    async with session_factory() as session:
        return await session.scalar(
            select(func.count()).select_from(model).where(model.service == slug)
        )


async def test_the_store_keeps_each_workspaces_connectors(world, session_factory):
    ada = await add_member(session_factory, "ada")
    created = await world.call("POST", "/custom-connectors", ada, _body())
    slug = created.json()["slug"]
    store = CustomConnectorStore()
    async with session_factory() as session:
        [row] = await store.list_all(session)
        assert (row.slug, row.owner_id, row.auth_type) == (slug, ada.id, "none")
        changed = await store.change(session, slug, name="Renamed")
        assert changed.name == "Renamed"
        await store.delete(session, slug)
        assert await store.list_all(session) == []
        with pytest.raises(LookupError):
            await store.change(session, slug, name="Gone")


async def test_same_slug_across_workspaces_stays_isolated(world, session_factory):
    ada = await add_member(session_factory, "ada")
    other_tenant = "tenant-other"
    slug = "custom-deadbeef"
    async with session_factory() as session:
        session.add(Tenant(id=other_tenant, slug=other_tenant, name="Other"))
        await session.flush()
        session.add_all(
            [
                CustomConnector(
                    tenant_id=TENANT_ZERO_ID,
                    slug=slug,
                    owner_id=ada.id,
                    audience="workspace",
                    url=URL,
                    name="Zero Connector",
                    description="In tenant zero.",
                    auth_type="none",
                ),
                CustomConnector(
                    tenant_id=other_tenant,
                    slug=slug,
                    owner_id=ada.id,
                    audience="workspace",
                    url="https://other.example.com/mcp",
                    name="Other Connector",
                    description="In other tenant.",
                    auth_type="none",
                ),
            ]
        )
        await session.commit()

    custom = world.broker.custom_connectors
    assert custom is not None
    await custom.load_all()

    with tenant_scope(TENANT_ZERO_ID):
        zero_entry = custom.get(slug)
        assert zero_entry is not None
        assert zero_entry.name == "Zero Connector"
    with tenant_scope(other_tenant):
        other_entry = custom.get(slug)
        assert other_entry is not None
        assert other_entry.name == "Other Connector"


async def test_a_personal_connector_is_its_adders_alone(world, session_factory):
    ada = await add_member(session_factory, "ada")
    bob = await add_member(session_factory, "bob")
    admin = await add_admin(session_factory, "root")

    created = await world.call("POST", "/custom-connectors", ada, _body())

    assert created.status_code == 201, created.text
    item = created.json()
    slug = item["slug"]
    assert slug.startswith("custom-") and len(slug) == 15
    assert item["status"] == "active"
    assert item["pass_through"] is True
    assert item["custom"]["can_edit"] and not item["custom"]["can_change_audience"]
    assert item["custom"]["added_by"] == {"id": ada.id, "name": "ada"}
    assert slug in await _listed(world, ada)
    for other in (bob, admin):
        assert slug not in await _listed(world, other)
        patched = await world.call(
            "PATCH", f"/custom-connectors/{slug}", other, {"name": "Mine"}
        )
        assert patched.status_code == 404
        flow = await world.call("POST", f"/custom-connectors/{slug}/connect", other)
        assert flow.status_code == 404


async def test_only_an_admin_adds_one_for_the_workspace(world, session_factory):
    bob = await add_member(session_factory, "bob")

    refused = await world.call(
        "POST", "/custom-connectors", bob, _body(audience="workspace")
    )

    assert refused.status_code == 403
    assert "admin" in refused.json()["detail"]


async def test_a_workspace_connector_is_edited_by_its_adder_or_an_admin(
    world, session_factory
):
    admin = await add_admin(session_factory, "root")
    bob = await add_member(session_factory, "bob")
    created = await world.call(
        "POST",
        "/custom-connectors",
        admin,
        _body(
            audience="workspace",
            links={"documentation": "https://docs.example.com"},
            icon_data_url=PNG_DATA_URL,
        ),
    )
    assert created.status_code == 201, created.text
    slug = created.json()["slug"]

    seen = (await _listed(world, bob))[slug]
    assert seen["status"] == "not_connected"
    assert not seen["custom"]["can_edit"]
    assert seen["links"] == {"documentation": "https://docs.example.com"}
    assert seen["custom"]["icon_data_url"].startswith("data:image/png;base64,")
    assert (
        await world.call("PATCH", f"/custom-connectors/{slug}", bob, {"name": "X"})
    ).status_code == 403
    assert (
        await world.call("DELETE", f"/custom-connectors/{slug}", bob)
    ).status_code == 403
    assert (
        await world.call("POST", f"/custom-connectors/{slug}/connect", bob)
    ).status_code == 204

    # Sent as null, the icon and links go; left out, the name stays.
    patched = await world.call(
        "PATCH",
        f"/custom-connectors/{slug}",
        admin,
        {"icon_data_url": None, "links": None, "description": "New words."},
    )
    assert patched.status_code == 200, patched.text
    item = patched.json()
    assert item["custom"]["icon_data_url"] is None
    assert item["links"] is None
    assert (item["name"], item["description"]) == ("Example", "New words.")

    # Made personal by an admin, everyone else's connection goes.
    personal = await world.call(
        "PATCH", f"/custom-connectors/{slug}", admin, {"audience": "personal"}
    )
    assert personal.status_code == 200, personal.text
    assert slug not in await _listed(world, bob)
    assert await _count(session_factory, ServiceConnection, slug) == 1


async def test_a_member_cannot_change_who_sees_it(world, session_factory):
    ada = await add_member(session_factory, "ada")
    slug = (await world.call("POST", "/custom-connectors", ada, _body())).json()["slug"]

    refused = await world.call(
        "PATCH", f"/custom-connectors/{slug}", ada, {"audience": "workspace"}
    )

    assert refused.status_code == 403


async def test_a_member_cannot_change_who_sees_it_from_a_stale_copy(
    world, session_factory
):
    ada = await add_member(session_factory, "ada")
    slug = (await world.call("POST", "/custom-connectors", ada, _body())).json()["slug"]
    # Made a workspace connector elsewhere; this process's copy still says personal.
    async with session_factory() as session:
        await CustomConnectorStore().change(session, slug, audience="workspace")
        await session.commit()

    refused = await world.call(
        "PATCH", f"/custom-connectors/{slug}", ada, {"audience": "personal"}
    )

    assert refused.status_code == 403
    async with session_factory() as session:
        assert (
            await CustomConnectorStore().locked(session, slug)
        ).audience == "workspace"


async def test_a_keyless_connector_is_granted_with_no_header(world, session_factory):
    ada = await add_member(session_factory, "ada")
    slug = (await world.call("POST", "/custom-connectors", ada, _body())).json()["slug"]
    agent = await _grant(session_factory, world.broker, ada, slug)

    assert await _servers(session_factory, world.broker, agent.id) == [
        {"name": slug, "url": URL, "headers": {}}
    ]
    async with session_factory() as session:
        token = await world.broker.issue(session, agent.id, Principal.agent_key(), slug)
    assert token.token


async def test_with_the_flag_off_none_is_listed_or_granted(world, session_factory):
    ada = await add_member(session_factory, "ada")
    slug = (await world.call("POST", "/custom-connectors", ada, _body())).json()["slug"]
    agent = await _grant(session_factory, world.broker, ada, slug)
    off = _plain_broker(session_factory)
    world.harness.gateway_app.state.service_broker = off

    assert await _listed(world, ada) == {}
    assert await _servers(session_factory, off, agent.id) == []


async def test_a_connector_needs_no_description_or_category(world, session_factory):
    ada = await add_member(session_factory, "ada")
    created = await world.call(
        "POST", "/custom-connectors", ada, _body(description="", category=None)
    )
    assert created.status_code == 201, created.text
    slug = created.json()["slug"]

    item = (await _listed(world, ada))[slug]
    assert (item["description"], item["category"]) == ("", None)
    agent = await _grant(session_factory, world.broker, ada, slug)
    assert await _servers(session_factory, world.broker, agent.id) == [
        {"name": slug, "url": URL, "headers": {}}
    ]
    patched = await world.call(
        "PATCH",
        f"/custom-connectors/{slug}",
        ada,
        {"description": "Example tools.", "category": "Data"},
    )
    assert (patched.json()["description"], patched.json()["category"]) == (
        "Example tools.",
        "Data",
    )
    cleared = await world.call(
        "PATCH",
        f"/custom-connectors/{slug}",
        ada,
        {"description": "", "category": None},
    )
    assert (cleared.json()["description"], cleared.json()["category"]) == ("", None)


async def test_a_key_connector_is_granted_with_its_key_without_allow_non_expiring_keys(
    world, session_factory
):
    ada = await add_member(session_factory, "ada")

    created = await world.call(
        "POST",
        "/custom-connectors",
        ada,
        _body(
            auth_type="api_key",
            header_name="X-Api-Key",
            header_prefix="Token ",
            api_key=KEY,
        ),
    )

    assert created.status_code == 201, created.text
    item = created.json()
    slug = item["slug"]
    assert item["status"] == "active"
    assert item["key"]["fields"][0]["name"] == "api_key"
    assert {"X-Api-Key": f"Token {KEY}"} in world.mcp_headers
    agent = await _grant(session_factory, world.broker, ada, slug)
    assert await _servers(session_factory, world.broker, agent.id) == [
        {"name": slug, "url": URL, "headers": {"X-Api-Key": "Token {api_key}"}}
    ]
    async with session_factory() as session:
        token = await world.broker.issue(session, agent.id, Principal.agent_key(), slug)
    assert json.loads(token.token)["secret"] == {"api_key": KEY}

    tools = await world.call("GET", f"/custom-connectors/{slug}/tools", ada)
    assert tools.status_code == 200, tools.text
    assert tools.json()["tools"] == [
        {"name": "search", "description": "Search things.", "changes_data": False},
        {"name": "create", "description": "Create a thing.", "changes_data": True},
    ]


async def test_a_refused_key_adds_nothing(world, session_factory):
    ada = await add_member(session_factory, "ada")

    refused = await world.call(
        "POST",
        "/custom-connectors",
        ada,
        _body(auth_type="api_key", header_name="X-Api-Key", api_key="wrong"),
    )

    assert 400 <= refused.status_code < 500
    assert await _listed(world, ada) == {}


async def test_an_oauth_connector_can_be_signed_in_to_on_the_web(
    world, session_factory
):
    ada = await add_member(session_factory, "ada")

    created = await world.call(
        "POST", "/custom-connectors", ada, _body(url=MCP_URL, auth_type="oauth")
    )

    assert created.status_code == 201, created.text
    item = created.json()
    assert (item["auth_type"], item["status"]) == ("oauth", "not_connected")
    assert item["web_sign_in"] is True
    assert item["pass_through"] is True
    assert item["levels_from_vendor"] is True


async def test_an_oauth_connector_registers_switch_as_it_is_added(
    world, session_factory
):
    ada = await add_member(session_factory, "ada")

    created = await world.call(
        "POST", "/custom-connectors", ada, _body(url=MCP_URL, auth_type="oauth")
    )

    assert created.status_code == 201, created.text
    slug = created.json()["slug"]
    [registration] = world.vendor.registrations
    assert "scope" not in registration
    async with session_factory() as session:
        stored = await session.get(ServiceOAuthClient, (slug, ""))
    assert stored is not None
    # A sign-in, here or in another process, starts through that client.
    for broker in (world.broker, await _other_process(session_factory)):
        assert broker.custom_connectors is not None
        entry = broker.custom_connectors.get(slug)
        assert entry is not None
        assert await entry.adapter.client_id({}) == stored.oauth_client_id  # type: ignore[attr-defined]
    assert len(world.vendor.registrations) == 1


async def test_an_oauth_connector_whose_server_refuses_to_register_switch_is_not_added(
    world, session_factory
):
    ada = await add_member(session_factory, "ada")
    world.vendor.fail[f"{ISSUER}/register"] = (
        400,
        {"error": "invalid_scope", "error_description": "Invalid scope"},
    )

    refused = await world.call(
        "POST", "/custom-connectors", ada, _body(url=MCP_URL, auth_type="oauth")
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == (
        "Example refused to register Switch as a client (HTTP 400: Invalid scope)."
    )
    async with session_factory() as session:
        for model in (CustomConnector, ServiceOAuthClient):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
    assert await _listed(world, ada) == {}


async def test_an_oauth_connector_hands_out_a_token_that_lasts_over_a_day(
    world, session_factory
):
    ada = await add_member(session_factory, "ada")
    slug = (
        await world.call(
            "POST", "/custom-connectors", ada, _body(url=MCP_URL, auth_type="oauth")
        )
    ).json()["slug"]
    # DataForSEO's access tokens live 36 hours.
    expires_at = time.time() + 36 * 3600
    async with session_factory() as session:
        await world.broker.connect(
            session,
            user_id=ada.id,
            service=slug,
            consent="write",
            granted_scopes=[],
            account_id=ada.id,
            external_identity="Example",
            secret=ConnectionSecret(
                {
                    "access_token": "synthetic-access",
                    "expires_at": expires_at,
                    "refresh_token": "synthetic-refresh",
                }
            ),
            oauth_client_id=None,
            method="oauth",
            choices={},
        )
    agent = await _grant(session_factory, world.broker, ada, slug)

    async with session_factory() as session:
        token = await world.broker.issue(session, agent.id, Principal.agent_key(), slug)

    assert token.token == "synthetic-access"
    assert token.expires_at == datetime.fromtimestamp(expires_at, UTC)


async def test_removing_it_removes_every_connection_and_grant(world, session_factory):
    admin = await add_admin(session_factory, "root")
    bob = await add_member(session_factory, "bob")
    slug = (
        await world.call(
            "POST", "/custom-connectors", admin, _body(audience="workspace")
        )
    ).json()["slug"]
    await world.call("POST", f"/custom-connectors/{slug}/connect", bob)
    agent = await _grant(session_factory, world.broker, bob, slug)
    assert await _count(session_factory, ServiceConnection, slug) == 2
    assert await _count(session_factory, ServiceGrant, slug) == 1

    removed = await world.call("DELETE", f"/custom-connectors/{slug}", admin)

    assert removed.status_code == 200, removed.text
    assert removed.json() == {"warnings": []}
    assert await _count(session_factory, ServiceConnection, slug) == 0
    assert await _count(session_factory, ServiceGrant, slug) == 0
    assert await _servers(session_factory, world.broker, agent.id) == []
    assert slug not in await _listed(world, bob)


async def test_removing_a_key_connector_says_what_to_revoke_at_the_server(
    world, session_factory
):
    admin = await add_admin(session_factory, "root")
    bob = await add_member(session_factory, "bob")
    slug = (
        await world.call(
            "POST",
            "/custom-connectors",
            admin,
            _body(
                audience="workspace",
                auth_type="api_key",
                header_name="X-Api-Key",
                api_key=KEY,
            ),
        )
    ).json()["slug"]
    connected = await world.call(
        "PUT", f"/service-connections/{slug}/key", bob, {"fields": {"api_key": KEY}}
    )
    assert connected.status_code == 200, connected.text

    removed = await world.call("DELETE", f"/custom-connectors/{slug}", admin)

    assert removed.status_code == 200, removed.text
    own, others = removed.json()["warnings"]
    assert "Revoke it in Example" in own
    assert "1 other person" in others and URL in others


async def _connect_keyless(
    session_factory: async_sessionmaker[AsyncSession],
    broker: ServiceBroker,
    user: User,
    slug: str,
) -> None:
    async with session_factory() as session:
        await broker.connect(
            session,
            user_id=user.id,
            service=slug,
            consent=KEY_CONSENT,
            granted_scopes=[],
            account_id=user.id,
            external_identity="Example",
            secret=keyless_secret(),
            oauth_client_id=None,
            method="keys",
            choices={},
        )


async def _other_process(session_factory) -> ServiceBroker:
    """Another Core process, whose copy of the connectors is read now and
    then hears of no change."""
    other = _broker(session_factory)
    assert other.custom_connectors is not None
    await other.custom_connectors.reload(TENANT_ZERO_ID)
    return other


async def test_a_connect_waits_for_a_change_to_personal_and_is_refused(
    world, session_factory
):
    admin = await add_admin(session_factory, "root")
    bob = await add_member(session_factory, "bob")
    slug = (
        await world.call(
            "POST", "/custom-connectors", admin, _body(audience="workspace")
        )
    ).json()["slug"]
    other = await _other_process(session_factory)

    # What the change route does, held open while the other process connects.
    async with session_factory() as changing:
        await CustomConnectorStore().change(changing, slug, audience="personal")
        connecting = asyncio.create_task(
            _connect_keyless(session_factory, other, bob, slug)
        )
        await asyncio.sleep(0.5)
        assert not connecting.done()
        await world.broker.remove_everyone(changing, slug, keep=admin.id)
        await changing.commit()

    with pytest.raises(ServiceError) as refused:
        await connecting
    assert refused.value.status_code == 404
    assert await _count(session_factory, ServiceConnection, slug) == 1


async def test_grants_and_tokens_follow_the_row_not_a_stale_copy(
    world, session_factory
):
    admin = await add_admin(session_factory, "root")
    bob = await add_member(session_factory, "bob")
    slug = (
        await world.call(
            "POST", "/custom-connectors", admin, _body(audience="workspace")
        )
    ).json()["slug"]
    await world.call("POST", f"/custom-connectors/{slug}/connect", bob)
    agent = await _grant(session_factory, world.broker, bob, slug)
    other = await _other_process(session_factory)
    # Made personal with bob's connection left behind, which the other
    # process's copy still calls a workspace connector.
    async with session_factory() as session:
        await CustomConnectorStore().change(session, slug, audience="personal")
        await session.commit()

    async with session_factory() as session:
        with pytest.raises(ServiceError) as issued:
            await other.issue(session, agent.id, Principal.agent_key(), slug)
    async with session_factory() as session:
        loaded = await session.get(Agent, agent.id)
        assert loaded is not None
        with pytest.raises(ServiceError) as granted:
            await other.set_grant(
                session,
                agent=loaded,
                actor_id=bob.id,
                service=slug,
                access=None,
                tool_mode=None,
                tools=None,
                resources={},
            )

    assert issued.value.status_code == 404
    assert granted.value.status_code == 404


async def test_tools_are_listed_only_with_ones_own_connection(world, session_factory):
    admin = await add_admin(session_factory, "root")
    bob = await add_member(session_factory, "bob")
    slug = (
        await world.call(
            "POST", "/custom-connectors", admin, _body(audience="workspace")
        )
    ).json()["slug"]

    refused = await world.call("GET", f"/custom-connectors/{slug}/tools", bob)

    assert refused.status_code == 409


async def test_inspect_and_test_ask_the_server(world, session_factory):
    ada = await add_member(session_factory, "ada")

    inspected = await world.call(
        "POST", "/custom-connectors/inspect", ada, {"url": URL}
    )
    assert inspected.status_code == 200, inspected.text
    assert inspected.json() == {
        "url": URL,
        "suggested_name": "Example",
        "auth_type": "none",
        "suggested_description": "Example tools.",
        "icon_data_url": PNG_DATA_URL,
    }
    tested = await world.call(
        "POST",
        "/custom-connectors/test",
        ada,
        {
            "url": URL,
            "auth_type": "api_key",
            "header_name": "X-Api-Key",
            "header_prefix": "Token ",
            "api_key": KEY,
        },
    )
    assert tested.status_code == 200, tested.text
    assert tested.json()["sign_in_ready"] is None
    assert [tool["name"] for tool in tested.json()["tools"]] == ["search", "create"]
    wrong = await world.call(
        "POST",
        "/custom-connectors/test",
        ada,
        {
            "url": URL,
            "auth_type": "api_key",
            "header_name": "X-Api-Key",
            "api_key": "no",
        },
    )
    assert wrong.status_code == 422
    assert "refused" in wrong.json()["detail"]
    assert (
        _tools_refusal("Example", ServiceAdapterError("No tools.")).detail
        == "No tools. Check that the address is the connector's URL."
    )
    bad = await world.call(
        "POST", "/custom-connectors/inspect", ada, {"url": "http://example.com"}
    )
    assert bad.status_code == 422
