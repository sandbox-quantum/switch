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
