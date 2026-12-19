"""Apps installed in a workspace (`apps/`)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import App, require_tenant_id


class AppStore:
    async def lock(self, session: AsyncSession) -> None:
        """Hold the bound workspace's app writes until the transaction ends,
        so two installs cannot both find a room kind free."""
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

    async def get_by_slug(self, session: AsyncSession, slug: str) -> App | None:
        app: App | None = await session.scalar(
            select(App).where(App.tenant_id == require_tenant_id(), App.slug == slug)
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
        """Every URL an app of the bound workspace is served at."""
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
        """Create the app with `slug`, as `new_id`, or replace the one there
        is with `values`. One statement, so processes starting at once cannot
        both create it."""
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

    async def delete(self, session: AsyncSession, slug: str) -> bool:
        """False where there was no such app."""
        deleted = await session.scalar(
            delete(App)
            .where(App.tenant_id == require_tenant_id(), App.slug == slug)
            .returning(App.id)
        )
        return deleted is not None
