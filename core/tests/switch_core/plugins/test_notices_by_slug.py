"""Change notices that name their plug-in by slug, against Postgres.

Two workspaces may each have a plug-in under the same slug, so a slug names
no workspace: the item a notice is about says which workspace's plug-in that
is, and that plug-in's secret must have signed it.

The notices run as the restricted role (`rls_harness`), the one the policies
apply to, so the cross-workspace lookups are proved to work where production
runs them.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from switch_core.db.engine import create_session_factory
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    Message,
    Plugin,
    Room,
    RoomItem,
    Tenant,
)
from switch_core.messages.notify import MessageListener
from switch_core.messages.recorded_types import ITEM_EVENT_TYPE
from switch_core.plugins.items import RoomItems
from switch_core.plugins.notices import (
    CHANGED_PATH,
    create_plugin_notice_router,
    notice_signature,
)
from switch_core.plugins.passes import verify_pass
from switch_core.tenant_context import tenant_scope
from tests.conftest import TEST_KEYRING, RLSHarness
from tests.routing import router_on

ITEM_TYPES = [
    {
        "name": "design",
        "instructions": "Open the design at {url}/designs/{ref} with the pass.",
        "accesses": ["read", "write"],
    }
]
DELIVERY_TIMEOUT = 10.0


def _secret_of(tenant_id: str) -> str:
    return f"the-store-secret-of-{tenant_id}"


def _items(factory: async_sessionmaker[AsyncSession]) -> RoomItems:
    return RoomItems(
        session_factory=factory,
        router=router_on(factory),
        keyring=TEST_KEYRING,
        apps_url=None,
    )


def _code(response: httpx.Response) -> str:
    return str(response.json()["detail"]["code"])


async def _tenant(harness: RLSHarness) -> str:
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    async with harness.owner() as session:
        session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        await session.commit()
    return tenant_id


async def _plugin(
    owner: async_sessionmaker[AsyncSession], tenant_id: str, slug: str, secret: str
) -> Plugin:
    with tenant_scope(tenant_id):
        async with owner() as session:
            plugin = Plugin(
                slug=slug,
                name=slug.title(),
                base_url=f"https://{slug}.example.com",
                encrypted_secret=TEST_KEYRING.encrypt(secret),
                item_types=ITEM_TYPES,
                created_by=None,
            )
            session.add(plugin)
            await session.commit()
            await session.refresh(plugin)
            return plugin


async def _room_with_item(
    owner: async_sessionmaker[AsyncSession], tenant_id: str, plugin_id: str
) -> tuple[str, str]:
    """A room of `tenant_id` with an item of the plugin's in it, and the
    workspace's system client to write its changes."""
    with tenant_scope(tenant_id):
        async with owner() as session:
            session.add(
                Client(
                    type="admin",
                    transport_user_id=f"@switch-admin-{tenant_id}:test",
                    display_name="admin",
                )
            )
            room = Room(
                transport_room_id=f"!items-{uuid.uuid4().hex[:8]}:test",
                name="items",
                description="",
            )
            session.add(room)
            await session.flush()
            item = RoomItem(
                room_id=room.id,
                plugin_id=plugin_id,
                type="design",
                ref=f"design-{uuid.uuid4().hex[:8]}",
                title="Home",
                summary={},
                revision=0,
                created_by=None,
            )
            session.add(item)
            await session.commit()
            return room.id, item.id


async def _send(
    client: httpx.AsyncClient, named: str, body: dict[str, Any], secret: str
) -> httpx.Response:
    raw = json.dumps(body).encode()
    timestamp = str(int(time.time()))
    return await client.post(
        CHANGED_PATH,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Switch-Plugin": named,
            "X-Switch-Timestamp": timestamp,
            "X-Switch-Signature": notice_signature(secret, timestamp, raw),
        },
    )


def _notice_client(items: RoomItems) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(create_plugin_notice_router(items))
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def _item(owner: async_sessionmaker[AsyncSession], item_id: str) -> RoomItem:
    async with owner() as session:
        item = await session.scalar(select(RoomItem).where(RoomItem.id == item_id))
        assert item is not None
        return item


@dataclass
class TwoWorkspaces:
    items: RoomItems
    # Each workspace's plug-in `store`, and its item in a room there.
    plugins: dict[str, Plugin]
    item_ids: dict[str, str]

    @property
    def other(self) -> str:
        return next(t for t in self.item_ids if t != TENANT_ZERO_ID)


@pytest.fixture
async def two_workspaces(rls_harness: RLSHarness) -> TwoWorkspaces:
    """A plug-in `store` in each of two workspaces, each with its own secret
    and an item of it in a room."""
    plugins = {}
    item_ids = {}
    for tenant_id in (TENANT_ZERO_ID, await _tenant(rls_harness)):
        plugins[tenant_id] = await _plugin(
            rls_harness.owner, tenant_id, "store", _secret_of(tenant_id)
        )
        _, item_ids[tenant_id] = await _room_with_item(
            rls_harness.owner, tenant_id, plugins[tenant_id].id
        )
    return TwoWorkspaces(
        items=_items(rls_harness.restricted), plugins=plugins, item_ids=item_ids
    )


async def test_a_notice_by_slug_changes_the_item_in_its_own_workspace(
    rls_harness: RLSHarness, two_workspaces: TwoWorkspaces
) -> None:
    item_ids = two_workspaces.item_ids
    other = two_workspaces.other

    async with _notice_client(two_workspaces.items) as client:
        for tenant_id, item_id in item_ids.items():
            applied = await _send(
                client,
                "store",
                {"item": item_id, "revision": 2, "title": tenant_id},
                _secret_of(tenant_id),
            )
            assert applied.status_code == 200, applied.text
            assert applied.json() == {"applied": True}
        stale = await _send(
            client,
            "store",
            {"item": item_ids[other], "revision": 1},
            _secret_of(other),
        )
        assert stale.json() == {"applied": False}

    for tenant_id, item_id in item_ids.items():
        item = await _item(rls_harness.owner, item_id)
        assert (item.tenant_id, item.revision, item.title) == (tenant_id, 2, tenant_id)
    async with rls_harness.owner() as session:
        rows = await session.scalars(
            select(Message.tenant_id).where(Message.event_type == ITEM_EVENT_TYPE)
        )
        assert sorted(rows) == sorted(item_ids)


async def test_a_notice_by_slug_is_refused_as_a_notice_by_id_is(
    rls_harness: RLSHarness, two_workspaces: TwoWorkspaces
) -> None:
    item_ids = two_workspaces.item_ids
    item_id = item_ids[TENANT_ZERO_ID]
    secret = _secret_of(TENANT_ZERO_ID)
    await _plugin(rls_harness.owner, TENANT_ZERO_ID, "another", "another-secret")

    async with _notice_client(two_workspaces.items) as client:
        wrong_secret = await _send(
            client, "store", {"item": item_id, "revision": 1}, "not-it"
        )
        assert (wrong_secret.status_code, _code(wrong_secret)) == (
            401,
            "BAD_SIGNATURE",
        )
        another_workspaces_secret = await _send(
            client,
            "store",
            {"item": item_id, "revision": 1},
            _secret_of(two_workspaces.other),
        )
        assert (
            another_workspaces_secret.status_code,
            _code(another_workspaces_secret),
        ) == (401, "BAD_SIGNATURE")
        unknown_slug = await _send(
            client, "nobody", {"item": item_id, "revision": 1}, secret
        )
        assert (unknown_slug.status_code, _code(unknown_slug)) == (
            404,
            "NO_SUCH_PLUGIN",
        )
        not_its_item = await _send(
            client, "another", {"item": item_id, "revision": 1}, "another-secret"
        )
        assert (not_its_item.status_code, _code(not_its_item)) == (
            404,
            "NO_SUCH_ITEM",
        )
        no_item = await _send(
            client, "store", {"item": "no-such-item", "revision": 1}, secret
        )
        assert (no_item.status_code, _code(no_item)) == (404, "NO_SUCH_ITEM")
        not_a_slug = await _send(
            client, "Not A Slug", {"item": item_id, "revision": 1}, secret
        )
        assert (not_a_slug.status_code, _code(not_a_slug)) == (404, "NO_SUCH_PLUGIN")
        no_body = await _send(client, "store", {"revision": 1}, secret)
        assert (no_body.status_code, _code(no_body)) == (422, "INVALID_NOTICE")

    for item_id in item_ids.values():
        assert (await _item(rls_harness.owner, item_id)).revision == 0


async def test_a_notice_by_id_still_names_the_one_plugin(
    two_workspaces: TwoWorkspaces,
) -> None:
    plugin_id = two_workspaces.plugins[TENANT_ZERO_ID].id
    secret = _secret_of(TENANT_ZERO_ID)
    item_ids = two_workspaces.item_ids

    async with _notice_client(two_workspaces.items) as client:
        applied = await _send(
            client, plugin_id, {"item": item_ids[TENANT_ZERO_ID], "revision": 1}, secret
        )
        assert applied.json() == {"applied": True}
        elsewhere = await _send(
            client,
            plugin_id,
            {"item": item_ids[two_workspaces.other], "revision": 1},
            secret,
        )
        assert (elsewhere.status_code, _code(elsewhere)) == (404, "NO_SUCH_ITEM")


async def test_a_pass_names_the_plugin_by_id_and_by_slug(
    rls_harness: RLSHarness, two_workspaces: TwoWorkspaces
) -> None:
    for tenant_id, item_id in two_workspaces.item_ids.items():
        plugin = two_workspaces.plugins[tenant_id]
        item = await _item(rls_harness.owner, item_id)
        issued = two_workspaces.items.issue_pass(
            item,
            plugin,
            access="read",
            subject="user-1",
            subject_kind="user",
        )
        claims = verify_pass(_secret_of(tenant_id), issued.token, int(time.time()))
        assert (claims.plugin, claims.plugin_slug, claims.tenant) == (
            plugin.id,
            "store",
            tenant_id,
        )


# ── Two replicas ─────────────────────────────────────────────────────────────


class _Woken:
    def __init__(self) -> None:
        self.rooms: list[str] = []
        self._anything = asyncio.Event()

    async def __call__(self, room_id: str) -> None:
        self.rooms.append(room_id)
        self._anything.set()

    async def wait(self) -> None:
        await asyncio.wait_for(self._anything.wait(), DELIVERY_TIMEOUT)
        self._anything.clear()


@pytest.fixture
async def replica_listeners(
    postgres_schema: str,
) -> AsyncIterator[tuple[MessageListener, MessageListener]]:
    listeners = tuple(
        MessageListener(
            lambda: create_async_engine(postgres_schema, poolclass=NullPool)
        )
        for _ in range(2)
    )
    for listener in listeners:
        await listener.start()
    try:
        for listener in listeners:
            await asyncio.wait_for(listener.connected.wait(), DELIVERY_TIMEOUT)
        yield listeners[0], listeners[1]
    finally:
        for listener in listeners:
            await listener.stop()


async def test_an_applied_notice_wakes_the_rooms_streams_on_another_replica(
    session_factory: async_sessionmaker[AsyncSession],
    postgres_schema: str,
    replica_listeners: tuple[MessageListener, MessageListener],
) -> None:
    """Slots run two switch-core processes behind one Service: the store's
    notice reaches one, a person's chat stream is served by the other. The
    change is written as the room's `com.switch.item` row, and the other
    process's listener, on its own connection, wakes the stream for it."""
    _, listener_b = replica_listeners
    secret = _secret_of(TENANT_ZERO_ID)
    engine_a = create_async_engine(postgres_schema)
    try:
        replica_a = _items(create_session_factory(engine_a))
        plugin = await _plugin(session_factory, TENANT_ZERO_ID, "store", secret)
        room_id, item_id = await _room_with_item(
            session_factory, TENANT_ZERO_ID, plugin.id
        )
        async with session_factory() as session:
            head = await session.scalar(
                select(func.coalesce(func.max(Message.seq), 0)).where(
                    Message.room_id == room_id
                )
            )

        stream = _Woken()
        listener_b.subscribe(room_id, stream)
        await stream.wait()
        stream.rooms.clear()

        async with _notice_client(replica_a) as client:
            applied = await _send(
                client,
                "store",
                {"item": item_id, "revision": 7, "title": "v7"},
                secret,
            )
        assert applied.json() == {"applied": True}

        await stream.wait()
        assert set(stream.rooms) == {room_id}
        async with session_factory() as session:
            rows = list(
                await session.scalars(
                    select(Message.content).where(
                        Message.room_id == room_id,
                        Message.seq > head,
                        Message.event_type == ITEM_EVENT_TYPE,
                    )
                )
            )
        assert rows == [{"item_id": item_id, "revision": 7, "removed": False}]
        listener_b.unsubscribe(room_id, stream)
    finally:
        await engine_a.dispose()
