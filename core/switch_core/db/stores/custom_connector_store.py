"""The connectors people add to a workspace themselves (`connections/custom.py`)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import CustomConnector, require_tenant_id


class CustomConnectorStore:
    async def list_all(self, session: AsyncSession) -> list[CustomConnector]:
        """Every custom connector in the bound workspace, oldest first."""
        return list(
            await session.scalars(
                select(CustomConnector)
                .where(CustomConnector.tenant_id == require_tenant_id())
                .order_by(CustomConnector.created_at, CustomConnector.slug)
            )
        )

    async def usable_by(
        self, session: AsyncSession, slug: str, user_id: str, *, lock: bool
    ) -> bool:
        """Whether the connector is still there for `user_id` to use: theirs,
        or the workspace's. With `lock`, its row is held FOR SHARE until the
        transaction ends, so a change of audience or a removal, which hold it
        FOR UPDATE while they remove connections, waits for this one."""
        query = select(CustomConnector.owner_id, CustomConnector.audience).where(
            CustomConnector.tenant_id == require_tenant_id(),
            CustomConnector.slug == slug,
        )
        row = (
            await session.execute(query.with_for_update(read=True) if lock else query)
        ).one_or_none()
        return row is not None and (
            row.audience == "workspace" or row.owner_id == user_id
        )

    async def locked(self, session: AsyncSession, slug: str) -> CustomConnector | None:
        """The connector's row, held FOR UPDATE until the transaction ends."""
        row: CustomConnector | None = await session.scalar(
            select(CustomConnector)
            .where(
                CustomConnector.tenant_id == require_tenant_id(),
                CustomConnector.slug == slug,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return row

    async def change(
        self, session: AsyncSession, slug: str, **fields: Any
    ) -> CustomConnector:
        """Set `fields` on the connector; LookupError where it is gone."""
        row = await session.scalar(
            update(CustomConnector)
            .where(
                CustomConnector.tenant_id == require_tenant_id(),
                CustomConnector.slug == slug,
            )
            .values(**fields)
            .returning(CustomConnector)
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise LookupError(f"No custom connector {slug!r}.")
        return row

    async def delete(self, session: AsyncSession, slug: str) -> None:
        await session.execute(
            delete(CustomConnector).where(
                CustomConnector.tenant_id == require_tenant_id(),
                CustomConnector.slug == slug,
            )
        )
