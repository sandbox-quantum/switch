"""Plugins and the items they keep in rooms, against Postgres."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Plugin, Room, RoomItem, Tenant
from switch_core.db.stores.plugin_store import PluginStore, RoomItemStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.tenant_lookup import tenant_of_plugin
from switch_core.tenant_context import tenant_scope
from tests.conftest import RLSHarness

PLUGINS = PluginStore()
ITEMS = RoomItemStore()
TYPES = [{"name": "design", "instructions": "", "accesses": ["read", "write"]}]


async def _put(session: AsyncSession, slug: str, name: str | None = None) -> Plugin:
    return await PLUGINS.put(
        session,
        new_id=uuid.uuid4().hex,
        slug=slug,
        values={
            "name": name or slug,
            "base_url": "http://127.0.0.1:8100",
            "encrypted_secret": "k1$x$y",
            "item_types": TYPES,
        },
        created_by=None,
    )


def _item(room_id: str, plugin_id: str, ref: str) -> RoomItem:
    return RoomItem(
        id=uuid.uuid4().hex,
        room_id=room_id,
        plugin_id=plugin_id,
        type="design",
        ref=ref,
        title=f"item {ref}",
        summary={"pages": 1},
        revision=0,
        created_by=None,
    )


async def _room(session: AsyncSession) -> Room:
    return await RoomStore().create(
        session,
        Room(
            transport_room_id=f"!{uuid.uuid4().hex}:test",
            name="room",
            description="",
        ),
    )


async def test_a_plugin_is_found_by_slug_and_listed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        made = await _put(session, "store")
        await _put(session, "another")
        await session.commit()
        found = await PLUGINS.get_by_slug(session, "store")
        assert found is not None and found.id == made.id
        assert [p.slug for p in await PLUGINS.list_all(session)] == [
            "another",
            "store",
        ]
        assert await PLUGINS.get_by_slug(session, "missing") is None


async def test_a_slug_is_one_plugin_per_workspace_changed_in_place(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        first = await _put(session, "store")
        again = await _put(session, "store", name="Renamed")
        assert again.id == first.id and again.name == "Renamed"
        assert [p.slug for p in await PLUGINS.list_all(session)] == ["store"]


async def test_items_are_listed_with_their_plugin_and_go_with_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        room = await _room(session)
        plugin = await _put(session, "store")
        first = await ITEMS.create(session, _item(room.id, plugin.id, "a"))
        second = await ITEMS.create(session, _item(room.id, plugin.id, "b"))
        await session.commit()

        listed = await ITEMS.list_for_room(session, room.id)
        assert sorted((item.id, p.slug) for item, p in listed) == sorted(
            [(first.id, "store"), (second.id, "store")]
        )
        assert await ITEMS.ref_taken(session, plugin.id, "design", "a")
        assert not await ITEMS.ref_taken(session, plugin.id, "design", "c")

        assert await PLUGINS.delete(session, "store")
        await session.commit()
        assert await ITEMS.list_for_room(session, room.id) == []
        assert not await PLUGINS.delete(session, "store")


async def test_an_items_ref_is_taken_once_per_plugin_and_type(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        room = await _room(session)
        plugin = await _put(session, "store")
        await ITEMS.create(session, _item(room.id, plugin.id, "a"))
        with pytest.raises(IntegrityError):
            await ITEMS.create(session, _item(room.id, plugin.id, "a"))


async def test_items_go_with_their_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        room = await _room(session)
        plugin = await _put(session, "store")
        item = await ITEMS.create(session, _item(room.id, plugin.id, "a"))
        await session.commit()
        await session.execute(delete(Room).where(Room.id == room.id))
        await session.commit()
        assert await ITEMS.get(session, item.id) is None


async def test_a_change_is_stored_only_when_newer_and_only_for_its_plugin(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        room = await _room(session)
        plugin = await _put(session, "store")
        other = await _put(session, "other")
        item = await ITEMS.create(session, _item(room.id, plugin.id, "a"))
        await session.commit()

        changed = await ITEMS.apply_change(
            session,
            plugin_id=plugin.id,
            item_id=item.id,
            revision=2,
            summary={"pages": 3},
            title=None,
        )
        assert changed is not None
        assert (changed.revision, changed.summary, changed.title) == (
            2,
            {"pages": 3},
            "item a",
        )
        for revision in (2, 1):
            assert (
                await ITEMS.apply_change(
                    session,
                    plugin_id=plugin.id,
                    item_id=item.id,
                    revision=revision,
                    summary={"pages": 0},
                    title="stale",
                )
                is None
            )
        assert (
            await ITEMS.apply_change(
                session,
                plugin_id=other.id,
                item_id=item.id,
                revision=9,
                summary=None,
                title="not yours",
            )
            is None
        )
        await session.commit()
        stored = await session.scalar(select(RoomItem).where(RoomItem.id == item.id))
        assert stored is not None
        assert (stored.revision, stored.summary, stored.title) == (
            2,
            {"pages": 3},
            "item a",
        )


async def test_a_room_takes_out_only_its_own_item(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        here = await _room(session)
        there = await _room(session)
        plugin = await _put(session, "store")
        item = await ITEMS.create(session, _item(there.id, plugin.id, "a"))
        assert not await ITEMS.delete(session, here.id, item.id)
        assert await ITEMS.delete(session, there.id, item.id)


@pytest.mark.no_ambient_tenant
async def test_a_plugin_is_found_from_outside_and_seen_only_in_its_workspace(
    rls_harness: RLSHarness,
) -> None:
    suffix = uuid.uuid4().hex[:8]
    tenant_a, tenant_b = f"tenant-a-{suffix}", f"tenant-b-{suffix}"
    async with rls_harness.owner() as session:
        for tenant_id in (tenant_a, tenant_b):
            session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        await session.flush()
        plugin_id = uuid.uuid4().hex
        session.add(
            Plugin(
                tenant_id=tenant_a,
                id=plugin_id,
                slug="store",
                name="store",
                base_url="http://127.0.0.1:8100",
                encrypted_secret="k1$x$y",
                item_types=TYPES,
                created_by=None,
            )
        )
        await session.commit()

    assert await tenant_of_plugin(rls_harness.restricted, plugin_id) == tenant_a
    assert await tenant_of_plugin(rls_harness.restricted, "no-such-plugin") is None
    with tenant_scope(tenant_b):
        async with rls_harness.restricted() as session:
            assert await PLUGINS.get(session, plugin_id) is None
            assert await PLUGINS.list_all(session) == []
    with tenant_scope(tenant_a):
        async with rls_harness.restricted() as session:
            found = await PLUGINS.get(session, plugin_id)
            assert found is not None and found.slug == "store"
