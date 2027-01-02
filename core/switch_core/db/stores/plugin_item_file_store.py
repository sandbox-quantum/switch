"""The files of items of kind `files` that Switch keeps for a plug-in, the
uploads on their way to them, and the objects waiting to be deleted.

A file is a `plugin_item_files` row: a path within its item, its size, type
and labels, and where its bytes are, `plugin_blobs` (by SHA-256) or the
object store (by key). Replacing or deleting a file whose bytes are an
object queues the object in `plugin_object_deletions`, in the same
transaction; bytes in `plugin_blobs` go with the next sweep
(`plugin_file_store.py`), which also clears what is left of an item that
went with its room.

Every write takes the workspace's file lock first, as that store's do.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import (
    PluginItemFile,
    PluginObjectDeletion,
    PluginUpload,
    require_tenant_id,
)


class PluginItemFileStore:
    async def files_of(
        self, session: AsyncSession, item_id: str
    ) -> list[PluginItemFile]:
        rows = await session.scalars(
            select(PluginItemFile)
            .where(
                PluginItemFile.tenant_id == require_tenant_id(),
                PluginItemFile.item_id == item_id,
            )
            .order_by(PluginItemFile.path)
        )
        return list(rows)

    async def get(
        self, session: AsyncSession, item_id: str, path: str
    ) -> PluginItemFile | None:
        found: PluginItemFile | None = await session.scalar(
            select(PluginItemFile).where(
                PluginItemFile.tenant_id == require_tenant_id(),
                PluginItemFile.item_id == item_id,
                PluginItemFile.path == path,
            )
        )
        return found

    async def totals(self, session: AsyncSession, item_id: str) -> tuple[int, int]:
        """How many files the item has, and their bytes."""
        count, size = (
            await session.execute(
                select(
                    func.count(), func.coalesce(func.sum(PluginItemFile.size), 0)
                ).where(
                    PluginItemFile.tenant_id == require_tenant_id(),
                    PluginItemFile.item_id == item_id,
                )
            )
        ).one()
        return int(count), int(size)

    async def put(
        self,
        session: AsyncSession,
        *,
        item_id: str,
        path: str,
        size: int,
        content_type: str,
        labels: dict[str, str],
        sha256: str | None,
        object_key: str | None,
    ) -> PluginItemFile:
        """Store the file at `path`, in place of the one there if any. Its
        bytes are in `plugin_blobs` (`sha256`) or the object store
        (`object_key`)."""
        await self.delete(session, item_id, path)
        file = PluginItemFile(
            tenant_id=require_tenant_id(),
            item_id=item_id,
            path=path,
            size=size,
            content_type=content_type,
            labels=labels,
            sha256=sha256,
            object_key=object_key,
        )
        session.add(file)
        await session.flush()
        await session.refresh(file)
        return file

    async def delete(self, session: AsyncSession, item_id: str, path: str) -> bool:
        """Delete the file at `path`, queueing its object for deletion; False
        where the item has none there."""
        row = (
            await session.execute(
                delete(PluginItemFile)
                .where(
                    PluginItemFile.tenant_id == require_tenant_id(),
                    PluginItemFile.item_id == item_id,
                    PluginItemFile.path == path,
                )
                .returning(PluginItemFile.object_key)
            )
        ).one_or_none()
        if row is None:
            return False
        if row[0] is not None:
            await self.queue_deletion(session, row[0])
        return True

    # ── Uploads ─────────────────────────────────────────────────────────────

    async def create_upload(
        self, session: AsyncSession, upload: PluginUpload
    ) -> PluginUpload:
        session.add(upload)
        await session.flush()
        return upload

    async def get_upload(
        self, session: AsyncSession, upload_id: str
    ) -> PluginUpload | None:
        found: PluginUpload | None = await session.scalar(
            select(PluginUpload).where(
                PluginUpload.tenant_id == require_tenant_id(),
                PluginUpload.id == upload_id,
            )
        )
        return found

    async def delete_upload(self, session: AsyncSession, upload_id: str) -> None:
        await session.execute(
            delete(PluginUpload).where(
                PluginUpload.tenant_id == require_tenant_id(),
                PluginUpload.id == upload_id,
            )
        )

    async def open_uploads(
        self, session: AsyncSession, item_id: str, now: datetime
    ) -> int:
        count: int | None = await session.scalar(
            select(func.count()).where(
                PluginUpload.tenant_id == require_tenant_id(),
                PluginUpload.item_id == item_id,
                PluginUpload.expires_at > now,
            )
        )
        return count or 0

    # ── Objects to delete ───────────────────────────────────────────────────

    async def queue_deletion(self, session: AsyncSession, object_key: str) -> None:
        await session.execute(
            insert(PluginObjectDeletion)
            .values(tenant_id=require_tenant_id(), object_key=object_key)
            .on_conflict_do_nothing()
        )

    async def queued_deletions(self, session: AsyncSession, limit: int) -> list[str]:
        rows = await session.scalars(
            select(PluginObjectDeletion.object_key)
            .where(PluginObjectDeletion.tenant_id == require_tenant_id())
            .order_by(PluginObjectDeletion.created_at)
            .limit(limit)
        )
        return list(rows)

    async def forget_deletions(self, session: AsyncSession, keys: list[str]) -> None:
        if not keys:
            return
        await session.execute(
            delete(PluginObjectDeletion).where(
                PluginObjectDeletion.tenant_id == require_tenant_id(),
                PluginObjectDeletion.object_key.in_(keys),
            )
        )
