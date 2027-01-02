"""Apps and the items they keep in rooms (`apps/`)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import App, RoomItem, require_tenant_id
from switch_core.db.stores.app_file_store import (
    AppFileStore,
    AppLookStore,
    AppVersionStore,
    look_owner,
    ui_owner,
)

_FILES = AppFileStore()
_LOOKS = AppLookStore()
_VERSIONS = AppVersionStore()


class AppStore:
    async def lock(self, session: AsyncSession) -> None:
        """Hold the bound workspace's app writes until the transaction
        ends, so two installs cannot both find a room kind free."""
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"apps:{require_tenant_id()}"},
        )

    async def list_all(self, session: AsyncSession) -> list[App]:
        """Every app of the bound workspace, by slug."""
        return list(
            await session.scalars(
                select(App)
                .where(App.tenant_id == require_tenant_id())
                .order_by(App.slug)
            )
        )

    async def get(self, session: AsyncSession, app_id: str) -> App | None:
        app: App | None = await session.scalar(
            select(App).where(
                App.tenant_id == require_tenant_id(), App.id == app_id
            )
        )
        return app

    async def get_by_slug(self, session: AsyncSession, slug: str) -> App | None:
        app: App | None = await session.scalar(
            select(App).where(
                App.tenant_id == require_tenant_id(), App.slug == slug
            )
        )
        return app

    async def owner_of_kind(self, session: AsyncSession, kind: str) -> App | None:
        """The app of the bound workspace that owns room kind `kind`."""
        app: App | None = await session.scalar(
            select(App).where(
                App.tenant_id == require_tenant_id(),
                App.room_kinds.contains([kind]),
            )
        )
        return app

    async def urls(self, session: AsyncSession) -> list[str]:
        """Every URL a app of the bound workspace serves its screens at."""
        rows = await session.scalars(
            select(App.urls).where(App.tenant_id == require_tenant_id())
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
    ) -> App:
        """Create the app with `slug`, as `new_id`, or replace the one
        there is with `values` (its columns, the secret among them). One
        statement, so processes starting at once cannot both create it."""
        statement = insert(App).values(
            tenant_id=require_tenant_id(),
            id=new_id,
            slug=slug,
            created_by=created_by,
            **values,
        )
        app: App | None = await session.scalar(
            statement.on_conflict_do_update(
                index_elements=[App.tenant_id, App.slug],
                set_={**values, "created_by": created_by, "updated_at": func.now()},
            )
            .returning(App)
            .execution_options(populate_existing=True)
        )
        assert app is not None, "an upsert returns its row"
        return app

    async def set_secret(
        self, session: AsyncSession, slug: str, encrypted_secret: str
    ) -> App | None:
        """Replace the app's secret; None where there is no such app."""
        app: App | None = await session.scalar(
            update(App)
            .where(App.tenant_id == require_tenant_id(), App.slug == slug)
            .values(encrypted_secret=encrypted_secret)
            .returning(App)
            .execution_options(populate_existing=True)
        )
        return app

    async def set_live_version(
        self, session: AsyncSession, slug: str, version: int
    ) -> App | None:
        """Serve `version` of the hosted app's screens; None where there
        is no such app."""
        app: App | None = await session.scalar(
            update(App)
            .where(App.tenant_id == require_tenant_id(), App.slug == slug)
            .values(live_version=version, updated_at=func.now())
            .returning(App)
            .execution_options(populate_existing=True)
        )
        return app

    async def delete(self, session: AsyncSession, slug: str) -> bool:
        """Delete the app, and with it every item it keeps in a room, the
        files Switch keeps for those items and for its screens, the versions
        of its package and how the workspace showed it. False where there was
        no such app."""
        app = await self.get_by_slug(session, slug)
        if app is None:
            return False
        await _FILES.delete_items_of_app(session, app.id)
        await _VERSIONS.delete_slug(session, slug)
        await session.execute(
            delete(App).where(
                App.tenant_id == require_tenant_id(), App.slug == slug
            )
        )
        await _LOOKS.delete(session, slug)
        await _FILES.delete_owner(session, ui_owner(slug))
        await _FILES.delete_owner(session, look_owner(slug))
        return True


class RoomItemStore:
    async def list_for_room(
        self, session: AsyncSession, room_id: str
    ) -> list[tuple[RoomItem, App]]:
        """The room's items with their apps, oldest first."""
        rows = await session.execute(
            select(RoomItem, App)
            .join(
                App,
                (App.tenant_id == RoomItem.tenant_id)
                & (App.id == RoomItem.app_id),
            )
            .where(
                RoomItem.tenant_id == require_tenant_id(), RoomItem.room_id == room_id
            )
            .order_by(RoomItem.created_at, RoomItem.id)
        )
        return [(item, app) for item, app in rows.tuples()]

    async def get(
        self, session: AsyncSession, item_id: str
    ) -> tuple[RoomItem, App] | None:
        row = (
            await session.execute(
                select(RoomItem, App)
                .join(
                    App,
                    (App.tenant_id == RoomItem.tenant_id)
                    & (App.id == RoomItem.app_id),
                )
                .where(
                    RoomItem.tenant_id == require_tenant_id(), RoomItem.id == item_id
                )
            )
        ).one_or_none()
        return None if row is None else (row[0], row[1])

    async def get_by_ids(
        self, session: AsyncSession, item_ids: list[str]
    ) -> dict[str, tuple[RoomItem, App]]:
        if not item_ids:
            return {}
        rows = await session.execute(
            select(RoomItem, App)
            .join(
                App,
                (App.tenant_id == RoomItem.tenant_id)
                & (App.id == RoomItem.app_id),
            )
            .where(RoomItem.tenant_id == require_tenant_id(), RoomItem.id.in_(item_ids))
        )
        return {item.id: (item, app) for item, app in rows.tuples()}

    async def ref_taken(
        self, session: AsyncSession, app_id: str, type_: str, ref: str
    ) -> bool:
        found = await session.scalar(
            select(RoomItem.id).where(
                RoomItem.tenant_id == require_tenant_id(),
                RoomItem.app_id == app_id,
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
        await _FILES.delete_item(session, item_id)
        return True

    async def apply_change(
        self,
        session: AsyncSession,
        *,
        app_id: str,
        item_id: str,
        revision: int,
        summary: dict[str, Any] | None,
        title: str | None,
    ) -> RoomItem | None:
        """Store the app's new revision of the item, with its summary and
        title where given, when it is newer than the one held. None where it
        is not, or where the app keeps no such item."""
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
                RoomItem.app_id == app_id,
                RoomItem.revision < revision,
            )
            .values(**values)
            .returning(RoomItem)
            .execution_options(populate_existing=True)
        )
        return item
