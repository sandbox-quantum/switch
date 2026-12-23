"""Plug-ins and the items they keep in rooms (`plugins/`)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import Plugin, RoomItem, require_tenant_id
from switch_core.db.stores.plugin_file_store import (
    PluginFileStore,
    PluginLookStore,
    PluginVersionStore,
    item_owner,
    look_owner,
    ui_owner,
)

_FILES = PluginFileStore()
_LOOKS = PluginLookStore()
_VERSIONS = PluginVersionStore()


class PluginStore:
    async def lock(self, session: AsyncSession) -> None:
        """Hold the bound workspace's plug-in writes until the transaction
        ends, so two installs cannot both find a room kind free."""
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"plugins:{require_tenant_id()}"},
        )

    async def list_all(self, session: AsyncSession) -> list[Plugin]:
        """Every plugin of the bound workspace, by slug."""
        return list(
            await session.scalars(
                select(Plugin)
                .where(Plugin.tenant_id == require_tenant_id())
                .order_by(Plugin.slug)
            )
        )

    async def get(self, session: AsyncSession, plugin_id: str) -> Plugin | None:
        plugin: Plugin | None = await session.scalar(
            select(Plugin).where(
                Plugin.tenant_id == require_tenant_id(), Plugin.id == plugin_id
            )
        )
        return plugin

    async def get_by_slug(self, session: AsyncSession, slug: str) -> Plugin | None:
        plugin: Plugin | None = await session.scalar(
            select(Plugin).where(
                Plugin.tenant_id == require_tenant_id(), Plugin.slug == slug
            )
        )
        return plugin

    async def owner_of_kind(self, session: AsyncSession, kind: str) -> Plugin | None:
        """The plug-in of the bound workspace that owns room kind `kind`."""
        plugin: Plugin | None = await session.scalar(
            select(Plugin).where(
                Plugin.tenant_id == require_tenant_id(),
                Plugin.room_kinds.contains([kind]),
            )
        )
        return plugin

    async def urls(self, session: AsyncSession) -> list[str]:
        """Every URL a plug-in of the bound workspace serves its screens at."""
        rows = await session.scalars(
            select(Plugin.urls).where(Plugin.tenant_id == require_tenant_id())
        )
        return [url for urls in rows for url in urls]

    async def put(
        self,
        session: AsyncSession,
        *,
        new_id: str,
        slug: str,
        values: dict[str, Any],
        created_by: str | None,
    ) -> Plugin:
        """Create the plug-in with `slug`, as `new_id`, or replace the one
        there is with `values` (its columns, the secret among them). One
        statement, so processes starting at once cannot both create it."""
        statement = insert(Plugin).values(
            tenant_id=require_tenant_id(),
            id=new_id,
            slug=slug,
            created_by=created_by,
            **values,
        )
        plugin: Plugin | None = await session.scalar(
            statement.on_conflict_do_update(
                index_elements=[Plugin.tenant_id, Plugin.slug],
                set_={**values, "created_by": created_by, "updated_at": func.now()},
            )
            .returning(Plugin)
            .execution_options(populate_existing=True)
        )
        assert plugin is not None, "an upsert returns its row"
        return plugin

    async def set_secret(
        self, session: AsyncSession, slug: str, encrypted_secret: str
    ) -> Plugin | None:
        """Replace the plug-in's secret; None where there is no such plug-in."""
        plugin: Plugin | None = await session.scalar(
            update(Plugin)
            .where(Plugin.tenant_id == require_tenant_id(), Plugin.slug == slug)
            .values(encrypted_secret=encrypted_secret)
            .returning(Plugin)
            .execution_options(populate_existing=True)
        )
        return plugin

    async def set_live_version(
        self, session: AsyncSession, slug: str, version: int
    ) -> Plugin | None:
        """Serve `version` of the hosted plug-in's screens; None where there
        is no such plug-in."""
        plugin: Plugin | None = await session.scalar(
            update(Plugin)
            .where(Plugin.tenant_id == require_tenant_id(), Plugin.slug == slug)
            .values(live_version=version, updated_at=func.now())
            .returning(Plugin)
            .execution_options(populate_existing=True)
        )
        return plugin

    async def delete(self, session: AsyncSession, slug: str) -> bool:
        """Delete the plugin, and with it every item it keeps in a room, the
        files Switch keeps for those items and for its screens, the versions
        of its package and how the workspace showed it. False where there was
        no such plugin."""
        plugin = await self.get_by_slug(session, slug)
        if plugin is None:
            return False
        await _FILES.delete_items_of_plugin(session, plugin.id)
        await _VERSIONS.delete_slug(session, slug)
        await session.execute(
            delete(Plugin).where(
                Plugin.tenant_id == require_tenant_id(), Plugin.slug == slug
            )
        )
        await _LOOKS.delete(session, slug)
        await _FILES.delete_owner(session, ui_owner(slug))
        await _FILES.delete_owner(session, look_owner(slug))
        return True


class RoomItemStore:
    async def list_for_room(
        self, session: AsyncSession, room_id: str
    ) -> list[tuple[RoomItem, Plugin]]:
        """The room's items with their plugins, oldest first."""
        rows = await session.execute(
            select(RoomItem, Plugin)
            .join(
                Plugin,
                (Plugin.tenant_id == RoomItem.tenant_id)
                & (Plugin.id == RoomItem.plugin_id),
            )
            .where(
                RoomItem.tenant_id == require_tenant_id(), RoomItem.room_id == room_id
            )
            .order_by(RoomItem.created_at, RoomItem.id)
        )
        return [(item, plugin) for item, plugin in rows.tuples()]

    async def get(
        self, session: AsyncSession, item_id: str
    ) -> tuple[RoomItem, Plugin] | None:
        row = (
            await session.execute(
                select(RoomItem, Plugin)
                .join(
                    Plugin,
                    (Plugin.tenant_id == RoomItem.tenant_id)
                    & (Plugin.id == RoomItem.plugin_id),
                )
                .where(
                    RoomItem.tenant_id == require_tenant_id(), RoomItem.id == item_id
                )
            )
        ).one_or_none()
        return None if row is None else (row[0], row[1])

    async def get_by_ids(
        self, session: AsyncSession, item_ids: list[str]
    ) -> dict[str, tuple[RoomItem, Plugin]]:
        if not item_ids:
            return {}
        rows = await session.execute(
            select(RoomItem, Plugin)
            .join(
                Plugin,
                (Plugin.tenant_id == RoomItem.tenant_id)
                & (Plugin.id == RoomItem.plugin_id),
            )
            .where(RoomItem.tenant_id == require_tenant_id(), RoomItem.id.in_(item_ids))
        )
        return {item.id: (item, plugin) for item, plugin in rows.tuples()}

    async def ref_taken(
        self, session: AsyncSession, plugin_id: str, type_: str, ref: str
    ) -> bool:
        found = await session.scalar(
            select(RoomItem.id).where(
                RoomItem.tenant_id == require_tenant_id(),
                RoomItem.plugin_id == plugin_id,
                RoomItem.type == type_,
                RoomItem.ref == ref,
            )
        )
        return found is not None

    async def create(self, session: AsyncSession, item: RoomItem) -> RoomItem:
        session.add(item)
        await session.flush()
        await session.refresh(item)
        return item

    async def delete(self, session: AsyncSession, room_id: str, item_id: str) -> bool:
        """Delete the item from the room, and the files Switch keeps for it;
        False where the room has no such item."""
        deleted = await session.scalar(
            delete(RoomItem)
            .where(
                RoomItem.tenant_id == require_tenant_id(),
                RoomItem.room_id == room_id,
                RoomItem.id == item_id,
            )
            .returning(RoomItem.id)
        )
        if deleted is None:
            return False
        await _FILES.delete_owner(session, item_owner(item_id))
        return True

    async def apply_change(
        self,
        session: AsyncSession,
        *,
        plugin_id: str,
        item_id: str,
        revision: int,
        summary: dict[str, Any] | None,
        title: str | None,
    ) -> RoomItem | None:
        """Store the plugin's new revision of the item, with its summary and
        title where given, when it is newer than the one held. None where it
        is not, or where the plugin keeps no such item."""
        values: dict[str, Any] = {"revision": revision, "updated_at": func.now()}
        if summary is not None:
            values["summary"] = summary
        if title is not None:
            values["title"] = title
        item: RoomItem | None = await session.scalar(
            update(RoomItem)
            .where(
                RoomItem.tenant_id == require_tenant_id(),
                RoomItem.id == item_id,
                RoomItem.plugin_id == plugin_id,
                RoomItem.revision < revision,
            )
            .values(**values)
            .returning(RoomItem)
            .execution_options(populate_existing=True)
        )
        return item
