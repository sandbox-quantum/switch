"""Marketo, connected with its client ID, secret and Munchkin ID, against
Postgres and a stand-in Marketo.

The credential never expires and only Marketo can revoke it, so it can be
connected and granted only where the server allows such keys
(`ALLOW_NON_EXPIRING_KEYS`). There, a granted agent's session host is handed
the three values, to add as headers to each MCP request; elsewhere Marketo
cannot be connected, and a key connected while it was allowed is refused at
issue time.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.adapters.api_key import ApiKeyAdapter
from switch_core.connections.broker import ServiceBroker
from switch_core.connections.loader import CATALOG
from switch_core.db.models import ServiceConnection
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
    BEFORE_SPLIT_CATALOG,
    STORE,
    agent_with_key,
    build_service_harness,
)
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    bearer,
    cookies_for,
)

KEYS = {
    "munchkin_id": MUNCHKIN_ID,
    "client_id": CLIENT_ID,
    "client_secret": CLIENT_SECRET,
}
NEVER_EXPIRES = (
    "Marketo only issues keys that never expire, and this Switch server "
    "doesn't allow those."
)


def _broker(
    session_factory: async_sessionmaker[AsyncSession],
    marketo: FakeMarketo,
    *,
    allow_non_expiring_keys: bool | frozenset[str],
) -> ServiceBroker:
    return ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=CATALOG,
        adapters={
            "marketo": ApiKeyAdapter(
                CATALOG["marketo"].definition,
                httpx.AsyncClient(transport=httpx.MockTransport(marketo)),
            )
        },
        organization_apps=None,
        disabled={},
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=None,
        allow_non_expiring_keys=allow_non_expiring_keys,
        feature_flags={"beta_connectors": True},
    )


def _use(harness: Harness, broker: ServiceBroker) -> None:
    harness.app.state.service_broker = broker
    harness.gateway_app.state.service_broker = broker


@pytest.fixture
def marketo() -> FakeMarketo:
    return FakeMarketo()


def _harness(
    session_factory: async_sessionmaker[AsyncSession],
    marketo: FakeMarketo,
    *,
    allow_non_expiring_keys: bool | frozenset[str],
) -> Harness:
    harness, _ = build_service_harness(
        session_factory,
        FakeVendor(),
        workspace_gate=False,
        catalog=BEFORE_SPLIT_CATALOG,
    )
    _use(
        harness,
        _broker(
            session_factory, marketo, allow_non_expiring_keys=allow_non_expiring_keys
        ),
    )
    return harness


async def _connect(harness: Harness, owner, fields: dict[str, str]):
    async with harness.client() as client:
        return await client.put(
            "/gateway/service-connections/marketo/key",
            json={"fields": fields},
            cookies=cookies_for(owner),
        )


async def _entry(harness: Harness, owner) -> dict:
    async with harness.client() as client:
        listed = await client.get(
            "/gateway/service-connections", cookies=cookies_for(owner)
        )
    return next(e for e in listed.json()["connections"] if e["slug"] == "marketo")


async def _grant(harness: Harness, owner, agent_id: str) -> None:
    async with harness.client() as client:
        granted = await client.put(
            f"/gateway/agents/{agent_id}/service-grants/marketo",
            json={"resources": {}},
            cookies=cookies_for(owner),
        )
    assert granted.status_code == 200, granted.text


async def _token(harness: Harness, agent_id: str, key: str) -> httpx.Response:
    async with harness.client() as client:
        return await client.post(
            f"/agents/{agent_id}/service-tokens/marketo", headers=bearer(key)
        )


class TestWhereKeysThatNeverExpireAreNotAllowed:
    async def test_marketo_cannot_be_connected(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        harness = _harness(session_factory, marketo, allow_non_expiring_keys=False)
        owner = await add_member(session_factory, "ada")

        entry = await _entry(harness, owner)
        response = await _connect(harness, owner, KEYS)

        assert entry["connectable"] is False
        assert (entry["unavailable_code"], entry["unavailable_reason"]) == (
            "key_never_expires",
            NEVER_EXPIRES,
        )
        assert response.status_code == 403, response.text
        assert response.json()["detail"] == NEVER_EXPIRES
        assert marketo.requests == []


class TestWhereTheServerNamesTheConnectorsAllowed:
    async def test_marketo_connects_and_is_issued_where_it_is_named(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        harness = _harness(
            session_factory, marketo, allow_non_expiring_keys=frozenset({"marketo"})
        )
        ada = await add_member(session_factory, "ada")
        agent_id, key = await agent_with_key(session_factory, ada, "marketer")

        assert (await _connect(harness, ada, KEYS)).status_code == 200
        await _grant(harness, ada, agent_id)
        issued = await _token(harness, agent_id, key)

        assert issued.status_code == 200, issued.text
        assert json.loads(issued.json()["token"])["public"] == {
            "munchkin_id": MUNCHKIN_ID
        }

    async def test_marketo_cannot_be_connected_where_only_others_are_named(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        harness = _harness(
            session_factory, marketo, allow_non_expiring_keys=frozenset({"datadog"})
        )
        owner = await add_member(session_factory, "ada")

        entry = await _entry(harness, owner)
        response = await _connect(harness, owner, KEYS)

        assert (entry["connectable"], entry["unavailable_code"]) == (
            False,
            "key_never_expires",
        )
        assert response.status_code == 403, response.text
        assert marketo.requests == []

    def test_a_connector_the_catalog_does_not_have_stops_the_server(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        with pytest.raises(ValueError, match="marketoo"):
            _broker(
                session_factory,
                marketo,
                allow_non_expiring_keys=frozenset({"marketoo"}),
            )


class TestConnect:
    async def test_the_keys_are_checked_and_named_by_the_api_user(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        harness = _harness(session_factory, marketo, allow_non_expiring_keys=True)
        owner = await add_member(session_factory, "ada")

        response = await _connect(harness, owner, KEYS)

        assert response.status_code == 200, response.text
        [request] = marketo.requests
        assert str(request.url) == (
            "https://123-abc-456.mktorest.com/identity/oauth/token"
        )
        # The secret goes in the form, never the URL.
        assert CLIENT_SECRET not in str(request.url)
        assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
        entry = await _entry(harness, owner)
        assert (entry["status"], entry["external_identity"]) == ("active", API_USER)
        assert entry["choices"] == {"munchkin_id": MUNCHKIN_ID}
        assert CLIENT_SECRET not in json.dumps(entry)
        async with session_factory() as session:
            [connection] = list(await session.scalars(select(ServiceConnection)))
        assert connection.account_id == API_USER

    async def test_a_munchkin_id_in_another_form_is_refused_unsent(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        harness = _harness(session_factory, marketo, allow_non_expiring_keys=True)
        owner = await add_member(session_factory, "ada")

        response = await _connect(
            harness, owner, {**KEYS, "munchkin_id": "evil.example.com/x"}
        )

        assert response.status_code == 422, response.text
        assert response.json()["detail"] == (
            "Munchkin ID is not in the form Marketo uses."
        )
        assert marketo.requests == []

    async def test_a_wrong_secret_is_refused(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        harness = _harness(session_factory, marketo, allow_non_expiring_keys=True)
        owner = await add_member(session_factory, "ada")

        response = await _connect(harness, owner, {**KEYS, "client_secret": "wrong"})

        assert response.status_code == 422, response.text
        assert "Marketo refused the key (HTTP 401)" in response.json()["detail"]
        async with session_factory() as session:
            assert list(await session.scalars(select(ServiceConnection))) == []


class TestUse:
    async def test_a_session_host_is_handed_the_three_values_for_its_headers(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        harness = _harness(session_factory, marketo, allow_non_expiring_keys=True)
        ada = await add_member(session_factory, "ada")
        agent_id, key = await agent_with_key(session_factory, ada, "marketer")
        assert (await _connect(harness, ada, KEYS)).status_code == 200
        await _grant(harness, ada, agent_id)

        async with harness.client() as client:
            grants = await client.get(
                f"/agents/{agent_id}/service-grants", headers=bearer(key)
            )
        issued = await _token(harness, agent_id, key)

        [grant] = grants.json()["grants"]
        assert grant["mcp_servers"] == [
            {
                "name": "marketo",
                "url": MCP_URL,
                "headers": {
                    "X-Marketo-Client-Id": "{client_id}",
                    "X-Marketo-Client-Secret": "{client_secret}",
                    "X-Marketo-Munchkin-Id": "{munchkin_id}",
                },
            }
        ]
        assert issued.status_code == 200, issued.text
        answer = issued.json()
        assert json.loads(answer["token"]) == {
            "public": {"munchkin_id": MUNCHKIN_ID},
            "secret": {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET},
        }
        assert (answer["expires_at"], answer["expires_in"]) == (None, None)
        remaining = datetime.fromisoformat(answer["use_until"]) - datetime.now(UTC)
        assert timedelta(minutes=59) < remaining <= timedelta(hours=1)

    async def test_a_removed_grant_is_refused_its_next_token(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        harness = _harness(session_factory, marketo, allow_non_expiring_keys=True)
        ada = await add_member(session_factory, "ada")
        agent_id, key = await agent_with_key(session_factory, ada, "marketer")
        assert (await _connect(harness, ada, KEYS)).status_code == 200
        await _grant(harness, ada, agent_id)
        assert (await _token(harness, agent_id, key)).status_code == 200
        async with harness.client() as client:
            removed = await client.delete(
                f"/gateway/agents/{agent_id}/service-grants/marketo",
                cookies=cookies_for(ada),
            )
        assert removed.status_code == 200, removed.text
        assert removed.json()["warning"] == (
            "Agents no longer have access. Your Marketo credentials stay valid in "
            "Marketo, but Switch will no longer use them."
        )

        refused = await _token(harness, agent_id, key)

        assert refused.status_code == 403, refused.text
        assert CLIENT_SECRET not in refused.text

    async def test_keys_connected_while_allowed_are_refused_once_they_are_not(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        harness = _harness(session_factory, marketo, allow_non_expiring_keys=True)
        ada = await add_member(session_factory, "ada")
        agent_id, key = await agent_with_key(session_factory, ada, "marketer")
        assert (await _connect(harness, ada, KEYS)).status_code == 200
        await _grant(harness, ada, agent_id)
        _use(harness, _broker(session_factory, marketo, allow_non_expiring_keys=False))

        refused = await _token(harness, agent_id, key)

        assert refused.status_code == 403, refused.text
        assert refused.json()["error"]["message"] == NEVER_EXPIRES
        assert CLIENT_SECRET not in refused.text

    async def test_disconnecting_says_only_marketo_can_revoke_the_keys(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        harness = _harness(session_factory, marketo, allow_non_expiring_keys=True)
        ada = await add_member(session_factory, "ada")
        agent_id, key = await agent_with_key(session_factory, ada, "marketer")
        assert (await _connect(harness, ada, KEYS)).status_code == 200
        await _grant(harness, ada, agent_id)
        assert (await _token(harness, agent_id, key)).status_code == 200

        async with harness.client() as client:
            removed = await client.delete(
                "/gateway/service-connections/marketo", cookies=cookies_for(ada)
            )

        assert removed.status_code == 200, removed.text
        assert removed.json()["warning"] == (
            "Switch removed the stored credentials. To invalidate them "
            "completely, reset the client secret in Marketo."
        )

    async def test_connecting_again_does_not_warn_about_keys_handed_out_before(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        harness = _harness(session_factory, marketo, allow_non_expiring_keys=True)
        ada = await add_member(session_factory, "ada")
        agent_id, key = await agent_with_key(session_factory, ada, "marketer")
        assert (await _connect(harness, ada, KEYS)).status_code == 200
        await _grant(harness, ada, agent_id)
        assert (await _token(harness, agent_id, key)).status_code == 200
        async with harness.client() as client:
            removed = await client.delete(
                "/gateway/service-connections/marketo", cookies=cookies_for(ada)
            )
        assert removed.status_code == 200, removed.text

        again = await _connect(harness, ada, KEYS)

        assert again.status_code == 200, again.text
        assert again.json()["warning"] is None

    async def test_replacing_the_keys_says_the_old_ones_stay_valid_once(
        self, session_factory, marketo: FakeMarketo
    ) -> None:
        marketo.clients["other-client"] = "other-secret"
        harness = _harness(session_factory, marketo, allow_non_expiring_keys=True)
        ada = await add_member(session_factory, "ada")
        agent_id, key = await agent_with_key(session_factory, ada, "marketer")
        assert (await _connect(harness, ada, KEYS)).status_code == 200
        await _grant(harness, ada, agent_id)
        assert (await _token(harness, agent_id, key)).status_code == 200

        replaced = await _connect(
            harness,
            ada,
            {**KEYS, "client_id": "other-client", "client_secret": "other-secret"},
        )

        assert replaced.status_code == 200, replaced.text
        assert replaced.json()["warning"] == (
            "Switch removed the stored credentials. To invalidate them "
            "completely, reset the client secret in Marketo."
        )
