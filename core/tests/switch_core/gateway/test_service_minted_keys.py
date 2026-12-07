"""Marketo, connected with a pasted client credential that Core mints with,
against Postgres and a stand-in Marketo.

The credential never expires, so it never reaches an agent: Core keeps it,
and each token request mints a token that lasts an hour or less, which is
all a session gets.
"""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.adapters.api_key import ApiKeyAdapter
from switch_core.connections.broker import ServiceBroker
from switch_core.connections.loader import CATALOG_ROOT, Connection, load_catalog
from switch_core.db.models import ServiceConnection, ServiceTokenIssuance
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from tests.conftest import TEST_KEYRING
from tests.switch_core.connections.fake_marketo import (
    API_USER,
    CLIENT_ID,
    CLIENT_SECRET,
    MCP_URL,
    MUNCHKIN_ID,
    FakeMarketo,
)
from tests.switch_core.connections.fake_vendor import FakeVendor
from tests.switch_core.connections.service_harness import (
    STORE,
    agent_with_key,
    build_service_harness,
    services_on_by_default,
)
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    bearer,
    cookies_for,
)

FIELDS = {
    "munchkin_id": MUNCHKIN_ID,
    "client_id": CLIENT_ID,
    "client_secret": CLIENT_SECRET,
}


@pytest.fixture
def vendor() -> FakeMarketo:
    return FakeMarketo()


@pytest.fixture
def catalog(monkeypatch) -> dict[str, Connection]:
    loaded = load_catalog(CATALOG_ROOT)
    monkeypatch.setattr("switch_core.gateway.service_connections.CATALOG", loaded)
    return loaded


@pytest.fixture
async def service(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: dict[str, Connection],
    vendor: FakeMarketo,
) -> tuple[Harness, ServiceBroker]:
    harness, _ = build_service_harness(
        session_factory, FakeVendor(), workspace_gate=False
    )
    broker = ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=catalog,
        adapters={
            "marketo": ApiKeyAdapter(
                catalog["marketo"].definition,
                httpx.AsyncClient(transport=httpx.MockTransport(vendor)),
            )
        },
        organization_apps=None,
        disabled={},
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=None,
        allow_non_expiring_keys=False,
    )
    harness.app.state.service_broker = broker
    harness.gateway_app.state.service_broker = broker
    await services_on_by_default(session_factory)
    return harness, broker


async def _connect(harness: Harness, owner, fields: dict[str, str]):
    async with harness.client() as client:
        return await client.put(
            "/gateway/service-connections/marketo/key",
            json={"fields": fields},
            cookies=cookies_for(owner),
        )


async def _grant(harness: Harness, owner, agent_id: str):
    async with harness.client() as client:
        return await client.put(
            f"/gateway/agents/{agent_id}/service-grants/marketo",
            json={"resources": {}},
            cookies=cookies_for(owner),
        )


async def _marketo(harness: Harness, owner) -> dict:
    async with harness.client() as client:
        listed = await client.get(
            "/gateway/service-connections", cookies=cookies_for(owner)
        )
    return next(e for e in listed.json()["connections"] if e["slug"] == "marketo")


async def test_marketo_is_connected_with_its_key_form(service) -> None:
    harness, _ = service
    owner = await add_member(harness.session_factory, "ada")

    entry = await _marketo(harness, owner)

    assert entry["connectable"] is True, entry
    assert entry["unavailable_code"] is None
    assert entry["auth_type"] == "api_key"
    assert [field["name"] for field in entry["key"]["fields"]] == [
        "munchkin_id",
        "client_id",
        "client_secret",
    ]


async def test_connect_checks_with_marketo_and_stores_the_credential_encrypted(
    service, vendor: FakeMarketo, caplog
) -> None:
    harness, _ = service
    owner = await add_member(harness.session_factory, "ada")

    response = await _connect(harness, owner, FIELDS)

    assert response.status_code == 200, response.text
    async with harness.session_factory() as session:
        [connection] = list(await session.scalars(select(ServiceConnection)))
    assert connection.method == "keys"
    assert connection.account_id == f"{MUNCHKIN_ID}:{API_USER}"
    assert connection.external_identity == f"{API_USER} · {MUNCHKIN_ID}"
    assert connection.choices == {"munchkin_id": MUNCHKIN_ID}
    assert CLIENT_SECRET not in connection.encrypted_secret
    assert CLIENT_SECRET not in caplog.text
    assert [str(r.url) for r in vendor.requests] == [
        "https://123-abc-456.mktorest.com/identity/oauth/token",
        MCP_URL,
    ]


async def test_an_instance_without_mcp_is_refused_and_nothing_is_stored(
    service, vendor: FakeMarketo
) -> None:
    harness, _ = service
    owner = await add_member(harness.session_factory, "ada")
    vendor.mcp_enabled = set()

    response = await _connect(harness, owner, FIELDS)

    assert response.status_code == 422, response.text
    assert "MCP isn't turned on for this Marketo account" in response.text
    async with harness.session_factory() as session:
        assert list(await session.scalars(select(ServiceConnection))) == []


async def test_an_agent_gets_only_a_minted_token_for_the_hour(
    service, vendor: FakeMarketo
) -> None:
    harness, _ = service
    owner = await add_member(harness.session_factory, "ada")
    agent_id, key = await agent_with_key(harness.session_factory, owner, "ops")
    assert (await _connect(harness, owner, FIELDS)).status_code == 200
    granted = await _grant(harness, owner, agent_id)
    assert granted.status_code == 200, granted.text

    async with harness.client() as client:
        grants = await client.get(
            f"/agents/{agent_id}/service-grants", headers=bearer(key)
        )
        token = await client.post(
            f"/agents/{agent_id}/service-tokens/marketo", headers=bearer(key)
        )

    [grant] = grants.json()["grants"]
    assert grant["mcp_servers"] == [
        {
            "name": "marketo",
            "url": MCP_URL,
            "headers": {
                "Authorization": "Bearer {access_token}",
                "X-Marketo-Munchkin-Id": "{munchkin_id}",
            },
        }
    ]
    assert token.status_code == 200, token.text
    body = token.json()
    assert json.loads(body["token"]) == {
        "secret": {"access_token": vendor.token},
        "public": {"munchkin_id": MUNCHKIN_ID},
    }
    assert CLIENT_SECRET not in token.text and CLIENT_ID not in token.text
    assert 3500 <= body["expires_in"] <= 3600
    async with harness.session_factory() as session:
        [issued] = list(await session.scalars(select(ServiceTokenIssuance)))
    assert issued.encrypted_token is None


async def test_a_credential_revoked_at_marketo_asks_the_owner_to_paste_again(
    service, vendor: FakeMarketo
) -> None:
    harness, _ = service
    owner = await add_member(harness.session_factory, "ada")
    agent_id, key = await agent_with_key(harness.session_factory, owner, "ops")
    assert (await _connect(harness, owner, FIELDS)).status_code == 200
    assert (await _grant(harness, owner, agent_id)).status_code == 200
    vendor.clients = {}

    async with harness.client() as client:
        token = await client.post(
            f"/agents/{agent_id}/service-tokens/marketo", headers=bearer(key)
        )

    assert token.status_code == 409, token.text
    async with harness.session_factory() as session:
        [connection] = list(await session.scalars(select(ServiceConnection)))
    assert (connection.status, connection.error_code) == (
        "needs_reauthorization",
        "token_refused",
    )
    entry = await _marketo(harness, owner)
    assert entry["reconnect_code"] == "token_refused"
    assert entry["reconnect_reason"] == (
        "Marketo refused the pasted keys. Paste new ones."
    )

    # Pasting a working credential again makes it active, and agents use it.
    vendor.clients = {CLIENT_ID: CLIENT_SECRET}
    assert (await _connect(harness, owner, FIELDS)).status_code == 200
    async with harness.client() as client:
        token = await client.post(
            f"/agents/{agent_id}/service-tokens/marketo", headers=bearer(key)
        )
    assert token.status_code == 200, token.text


@pytest.mark.parametrize("identity_status", [400, 404, 429, 503])
async def test_a_failed_mint_that_is_no_refusal_keeps_the_connection(
    service, vendor: FakeMarketo, identity_status: int
) -> None:
    harness, _ = service
    owner = await add_member(harness.session_factory, "ada")
    agent_id, key = await agent_with_key(harness.session_factory, owner, "ops")
    assert (await _connect(harness, owner, FIELDS)).status_code == 200
    assert (await _grant(harness, owner, agent_id)).status_code == 200
    vendor.identity_status = identity_status

    async with harness.client() as client:
        token = await client.post(
            f"/agents/{agent_id}/service-tokens/marketo", headers=bearer(key)
        )

    assert token.status_code != 200, token.text
    async with harness.session_factory() as session:
        [connection] = list(await session.scalars(select(ServiceConnection)))
    assert (connection.status, connection.error_code) == ("active", None)


async def test_a_token_too_close_to_expiry_keeps_the_connection(
    service, vendor: FakeMarketo
) -> None:
    harness, _ = service
    owner = await add_member(harness.session_factory, "ada")
    agent_id, key = await agent_with_key(harness.session_factory, owner, "ops")
    assert (await _connect(harness, owner, FIELDS)).status_code == 200
    assert (await _grant(harness, owner, agent_id)).status_code == 200
    vendor.expires_in = 90

    async with harness.client() as client:
        token = await client.post(
            f"/agents/{agent_id}/service-tokens/marketo", headers=bearer(key)
        )

    assert token.status_code == 503, token.text
    assert token.json()["error"]["retryable"] is True
    async with harness.session_factory() as session:
        [connection] = list(await session.scalars(select(ServiceConnection)))
    assert (connection.status, connection.error_code) == ("active", None)


async def test_removing_a_grant_says_the_token_stays_valid_at_marketo(
    service,
) -> None:
    harness, _ = service
    owner = await add_member(harness.session_factory, "ada")
    agent_id, key = await agent_with_key(harness.session_factory, owner, "ops")
    assert (await _connect(harness, owner, FIELDS)).status_code == 200
    assert (await _grant(harness, owner, agent_id)).status_code == 200
    async with harness.client() as client:
        token = await client.post(
            f"/agents/{agent_id}/service-tokens/marketo", headers=bearer(key)
        )
        assert token.status_code == 200, token.text
        removed = await client.delete(
            f"/gateway/agents/{agent_id}/service-grants/marketo",
            cookies=cookies_for(owner),
        )

    assert removed.status_code == 200, removed.text
    assert "Your Marketo token remains valid until" in removed.json()["warning"]


async def test_disconnecting_says_only_marketo_can_revoke_the_credential(
    service,
) -> None:
    harness, _ = service
    owner = await add_member(harness.session_factory, "ada")
    assert (await _connect(harness, owner, FIELDS)).status_code == 200

    async with harness.client() as client:
        response = await client.delete(
            "/gateway/service-connections/marketo", cookies=cookies_for(owner)
        )

    assert response.status_code == 200, response.text
    assert "can't revoke them" in response.json()["warning"]


async def test_disconnecting_and_connecting_again_warn_only_once(service) -> None:
    harness, _ = service
    owner = await add_member(harness.session_factory, "ada")
    agent_id, key = await agent_with_key(harness.session_factory, owner, "ops")
    assert (await _connect(harness, owner, FIELDS)).status_code == 200
    assert (await _grant(harness, owner, agent_id)).status_code == 200
    async with harness.client() as client:
        token = await client.post(
            f"/agents/{agent_id}/service-tokens/marketo", headers=bearer(key)
        )
        assert token.status_code == 200, token.text
        removed = await client.delete(
            "/gateway/service-connections/marketo", cookies=cookies_for(owner)
        )

    assert removed.status_code == 200, removed.text
    warning = removed.json()["warning"]
    assert "can't revoke them" in warning
    assert "remains valid" not in warning
    connected = await _connect(harness, owner, FIELDS)
    assert connected.status_code == 200, connected.text
    assert connected.json()["warning"] is None
