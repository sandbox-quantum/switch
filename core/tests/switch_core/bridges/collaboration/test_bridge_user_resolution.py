"""User resolution on a bridge: directory hits persist, and a Switch user
resolves to their platform identity claims-first.

A directory hit used to answer the caller and leave no record, so the next
step that read the database (room membership, addressing, export) did not see
the person the resolution had just found. These tests pin the persisted-hit
behaviour.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import DirectoryUser
from switch_core.db.base import Base
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    CollaborationBridge,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.external_user_store import ExternalUserStore


class _DirectoryAdapter:
    """Serves one directory; counts lookups so the DB fast path is provable."""

    def __init__(self, directory: list[DirectoryUser]) -> None:
        self.directory = directory
        self.searches: list[str] = []

    async def search_directory_users(self, query: str) -> list[DirectoryUser]:
        self.searches.append(query)
        return self.directory

    def prime_mention_targets(self, targets: dict[str, str]) -> None:
        pass


class _FakeLifecycle:
    """Creates a real Client row with the row saying whose it is, and hands
    back its id the way `create_and_start` does."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def create_and_start(
        self,
        *,
        client_type: str,
        display_name: str,
        localpart: str,
        whose: Callable[[Client], Base],
    ):
        async with self._sf() as session:
            client = Client(
                transport_user_id=f"@{localpart}:test.local",
                display_name=display_name,
                type=client_type,
            )
            session.add(client)
            await session.flush()
            session.add(whose(client))
            await session.commit()

            class _Handle:
                client_id = client.id
                transport_user_id = client.transport_user_id

            return _Handle()


async def _seed_bridge(session_factory) -> str:
    async with session_factory() as session:
        workspace_consumer = Client(
            transport_user_id="@bridge:test.local",
            display_name="bridge",
            type="collaboration_bridge",
        )
        session.add(workspace_consumer)
        await session.flush()
        bridge = CollaborationBridge(
            type="slack",
            display_name="Slack",
            client_id=workspace_consumer.id,
            status="active",
        )
        session.add(bridge)
        await session.commit()
        return bridge.id


def _core(
    session_factory,
    bridge_id: str,
    adapter: _DirectoryAdapter,
) -> CollaborationCore:
    core = object.__new__(CollaborationCore)
    core._bridge_id = bridge_id
    core._bridge_type = "slack"
    core._adapter = adapter
    core._session_factory = session_factory
    core._external_user_store = ExternalUserStore()
    core._agent_store = AgentStore()
    core._client_lifecycle = _FakeLifecycle(session_factory)
    core._human_actors = {}
    core._human_actor_locks = {}
    core._human_user_ids = set()
    core._bridge_tenant_id = TENANT_ZERO_ID
    return core


CAROL = DirectoryUser(
    external_user_id="U-carol",
    username="carol",
    display_name="Carol",
    email="carol@example.com",
)


@pytest.mark.asyncio
async def test_directory_hit_is_persisted(session_factory):
    bridge_id = await _seed_bridge(session_factory)
    adapter = _DirectoryAdapter([CAROL])
    core = _core(session_factory, bridge_id, adapter)

    resolved = await core.resolve_external_user_id_map(["carol"])
    assert resolved == {"carol": "U-carol"}

    async with session_factory() as session:
        row = await ExternalUserStore().get_by_external_id(
            session, bridge_id, "U-carol"
        )
    assert row is not None
    assert row.external_username == "carol"

    # Second resolution answers from the database, not the platform.
    resolved_again = await core.resolve_external_user_id_map(["carol"])
    assert resolved_again == {"carol": "U-carol"}
    assert adapter.searches == ["carol"]


@pytest.mark.asyncio
async def test_directory_matches_email_case_insensitively(session_factory):
    bridge_id = await _seed_bridge(session_factory)
    core = _core(session_factory, bridge_id, _DirectoryAdapter([CAROL]))

    resolved = await core.resolve_external_user_id_map(["Carol@Example.COM"])
    assert resolved == {"Carol@Example.COM": "U-carol"}
