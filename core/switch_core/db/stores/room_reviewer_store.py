"""Store for room-level human reviewer role assignments."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import RoomReviewer, require_tenant_id


class RoomReviewerStore:
    """CRUD and authorization queries for `room_reviewers`."""

    async def add(
        self,
        db: AsyncSession,
        *,
        room_id: str,
        role_name: str,
        user_id: str,
        granted_by: str | None = None,
    ) -> None:
        tenant_id = require_tenant_id()
        stmt = (
            pg_insert(RoomReviewer)
            .values(
                tenant_id=tenant_id,
                room_id=room_id,
                role_name=role_name,
                user_id=user_id,
                granted_by=granted_by,
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "room_id", "role_name", "user_id"]
            )
        )
        await db.execute(stmt)

    async def remove(
        self,
        db: AsyncSession,
        *,
        room_id: str,
        role_name: str,
        user_id: str,
    ) -> None:
        tenant_id = require_tenant_id()
        stmt = delete(RoomReviewer).where(
            RoomReviewer.tenant_id == tenant_id,
            RoomReviewer.room_id == room_id,
            RoomReviewer.role_name == role_name,
            RoomReviewer.user_id == user_id,
        )
        await db.execute(stmt)

    async def list_for_role(
        self,
        db: AsyncSession,
        *,
        room_id: str,
        role_name: str,
    ) -> list[str]:
        tenant_id = require_tenant_id()
        stmt = (
            select(RoomReviewer.user_id)
            .where(
                RoomReviewer.tenant_id == tenant_id,
                RoomReviewer.room_id == room_id,
                RoomReviewer.role_name == role_name,
            )
            .order_by(RoomReviewer.granted_at.asc(), RoomReviewer.user_id.asc())
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())

    async def has_role(
        self,
        db: AsyncSession,
        *,
        room_id: str,
        role_name: str,
        user_ids: set[str],
    ) -> bool:
        if not user_ids:
            return False
        tenant_id = require_tenant_id()
        stmt = (
            select(RoomReviewer.user_id)
            .where(
                RoomReviewer.tenant_id == tenant_id,
                RoomReviewer.room_id == room_id,
                RoomReviewer.role_name == role_name,
                RoomReviewer.user_id.in_(user_ids),
            )
            .limit(1)
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none() is not None
