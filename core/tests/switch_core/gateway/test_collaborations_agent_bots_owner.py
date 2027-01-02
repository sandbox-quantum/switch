"""A workspace admin is shown whose Zulip account a connection makes its agent
bots with, which is also whether it makes any; nobody else is shown it."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.bridges.collaboration.zulip.adapter import ZulipAdapter
from switch_core.bridges.collaboration.zulip.config import ZulipConnectionConfig
from switch_core.db.models import Client, CollaborationBridge
from switch_core.gateway.collaborations import list_bridges
from tests.switch_core.gateway.test_collaborations_authz import (
    _BRIDGE_STORE,
    _ROOM_STORE,
    _admin,
)
from tests.switch_core.telemetry.test_bridge_connect_reporting import (
    _service_with_telemetry,
)

_ZULIP = {
    "server_url": "https://zulip.example.org",
    "bot_email": "switch-bot@zulip.example.org",
    "api_key": "bot-key",
}
_OWNER = {"owner_email": "ada@example.org", "owner_api_key": "owner-key"}


async def _bridge(
    session_factory: async_sessionmaker[AsyncSession],
    bridge_type: str,
    connection_config: dict[str, object],
) -> str:
    async with session_factory() as session:
        client = Client(
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:12]}:test",
            display_name="bridge client",
            type="bridge",
        )
        session.add(client)
        await session.flush()
        bridge = CollaborationBridge(
            type=bridge_type,
            display_name=bridge_type,
            client_id=client.id,
            status="active",
            connection_config=connection_config,
        )
        session.add(bridge)
        await session.commit()
        return bridge.id


async def _owners(
    session_factory: async_sessionmaker[AsyncSession], *, is_admin: bool
) -> dict[str, str | None]:
    lifecycle, _ = _service_with_telemetry(session_factory)
    lifecycle.register_adapter("zulip", ZulipAdapter, ZulipConnectionConfig)
    lifecycle.register_adapter(
        "mattermost", MattermostAdapter, MattermostConnectionConfig
    )
    async with session_factory() as session:
        listed = await list_bridges(
            session, _BRIDGE_STORE, _ROOM_STORE, lifecycle, _admin(), is_admin
        )
    return {d.bridge_id: d.agent_bots_owner for d in listed}


@pytest.fixture
async def bridges(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, str]:
    return {
        "bots on": await _bridge(session_factory, "zulip", {**_ZULIP, **_OWNER}),
        "bots off": await _bridge(session_factory, "zulip", _ZULIP),
        "no such bots": await _bridge(
            session_factory,
            "mattermost",
            {"url": "https://mm.example.org", "bot_token": "token"},
        ),
    }


async def test_an_admin_is_shown_the_owner_while_agent_bots_are_on(
    session_factory: async_sessionmaker[AsyncSession], bridges: dict[str, str]
) -> None:
    owners = await _owners(session_factory, is_admin=True)
    assert {name: owners[id_] for name, id_ in bridges.items()} == {
        "bots on": "ada@example.org",
        "bots off": None,
        "no such bots": None,
    }


async def test_nobody_else_is_shown_it(
    session_factory: async_sessionmaker[AsyncSession], bridges: dict[str, str]
) -> None:
    owners = await _owners(session_factory, is_admin=False)
    assert {owners[id_] for id_ in bridges.values()} == {None}
