"""The files Switch keeps for a workspace's plug-ins, and the versions of
hosted plug-ins' packages.

A file is a `plugin_files` row naming its owner (`ui:<plug-in slug>`,
`look:<plug-in slug>` or `item:<room item id>`), version and path, and pointing at its bytes in
`plugin_blobs` by SHA-256, kept once however many files share them. The files
of an item of kind `files` (`plugin_item_file_store.py`) point at the same
bytes, where theirs are not in the object store. Nothing
but these stores deletes them: an owner's files go when the owner does
(`PluginStore.delete`, `RoomItemStore.delete`), and `sweep` then deletes the
bytes no file points at any more. An item that went with its room, which the
database deletes on its own, leaves its files until the next sweep in the
workspace.

Every write here takes the workspace's file lock first (`lock`), so a sweep
cannot delete bytes another transaction is just then pointing a file at.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import (
    Plugin,
    PluginBlob,
    PluginFile,
    PluginLook,
    PluginVersion,
    require_tenant_id,
)

ITEM_OWNER_PREFIX = "item:"
LOOK_OWNER_PREFIX = "look:"
UI_OWNER_PREFIX = "ui:"


def item_owner(item_id: str) -> str:
    return f"{ITEM_OWNER_PREFIX}{item_id}"


def ui_owner(slug: str) -> str:
    return f"{UI_OWNER_PREFIX}{slug}"


def look_owner(slug: str) -> str:
    """The owner of the cover image a workspace gave plug-in `slug`."""
    return f"{LOOK_OWNER_PREFIX}{slug}"


@dataclass(frozen=True)
class FileMeta:
    path: str
    sha256: str
    size: int
    content_type: str


@dataclass(frozen=True)
class StoredFile:
    path: str
    sha256: str
    size: int
    content_type: str
    data: bytes


@dataclass(frozen=True)
class NewFile:
    path: str
    content_type: str
    data: bytes


# The objects of rows a statement's `gone` deleted, queued for deletion in the
# object store.
_QUEUE_GONE = (
    "INSERT INTO plugin_object_deletions (tenant_id, object_key) "
    "SELECT :tenant, object_key FROM gone WHERE object_key IS NOT NULL "
    "ON CONFLICT DO NOTHING"
)


async def _forget_item_files(
    session: AsyncSession, where: str, params: dict[str, Any]
) -> None:
    """Delete the files, and the uploads on their way, of the items `where`
    names (as `f.item_id`), queueing their objects for deletion."""
    for table in ("plugin_item_files", "plugin_uploads"):
        await session.execute(
            text(
                f"WITH gone AS (DELETE FROM {table} f "
                f"WHERE f.tenant_id = :tenant AND {where} "
                "RETURNING f.object_key) " + _QUEUE_GONE
            ),
            {"tenant": require_tenant_id(), **params},
        )


class PluginFileStore:
    async def lock(self, session: AsyncSession) -> None:
        """Hold the bound workspace's plug-in file writes until the
        transaction ends."""
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"plugin-files:{require_tenant_id()}"},
        )

    async def put_version(
        self, session: AsyncSession, owner: str, version: int, files: list[NewFile]
    ) -> None:
        """Store `files` as `owner`'s `version`, which it must not have yet."""
        await self.lock(session)
        tenant_id = require_tenant_id()
        blobs: dict[str, bytes] = {}
        rows: list[dict[str, Any]] = []
        for file in files:
            digest = hashlib.sha256(file.data).hexdigest()
            blobs[digest] = file.data
            rows.append(
                {
                    "tenant_id": tenant_id,
                    "owner": owner,
                    "version": version,
                    "path": file.path,
                    "sha256": digest,
                    "size": len(file.data),
                    "content_type": file.content_type,
                }
            )
        for data in blobs.values():
            await self.put_blob(session, data)
        await session.execute(insert(PluginFile), rows)

    async def put_blob(self, session: AsyncSession, data: bytes) -> str:
        """Keep `data` once for the bound workspace; its SHA-256. The caller
        holds the file lock and points a file at it before committing."""
        digest = hashlib.sha256(data).hexdigest()
        await session.execute(
            insert(PluginBlob)
            .values(
                tenant_id=require_tenant_id(),
                sha256=digest,
                size=len(data),
                data=data,
            )
            .on_conflict_do_nothing(
                index_elements=[PluginBlob.tenant_id, PluginBlob.sha256]
            )
        )
        return digest

    async def blob(self, session: AsyncSession, sha256: str) -> bytes | None:
        data: bytes | None = await session.scalar(
            select(PluginBlob.data).where(
                PluginBlob.tenant_id == require_tenant_id(),
                PluginBlob.sha256 == sha256,
            )
        )
        return data

    async def latest_version(self, session: AsyncSession, owner: str) -> int | None:
        latest: int | None = await session.scalar(
            select(func.max(PluginFile.version)).where(
                PluginFile.tenant_id == require_tenant_id(), PluginFile.owner == owner
            )
        )
        return latest

    async def list_version(
        self, session: AsyncSession, owner: str, version: int
    ) -> list[FileMeta]:
        """Metadata for every file of `owner`'s `version`, without reading blob bytes."""
        rows = await session.scalars(
            select(PluginFile)
            .where(
                PluginFile.tenant_id == require_tenant_id(),
                PluginFile.owner == owner,
                PluginFile.version == version,
            )
            .order_by(PluginFile.path)
        )
        return [
            FileMeta(
                path=file.path,
                sha256=file.sha256,
                size=file.size,
                content_type=file.content_type,
            )
            for file in rows
        ]

    async def get_meta(
        self, session: AsyncSession, owner: str, version: int, path: str
    ) -> FileMeta | None:
        """Metadata for one file of `owner`'s `version`, without reading blob bytes."""
        file: PluginFile | None = await session.scalar(
            select(PluginFile).where(
                PluginFile.tenant_id == require_tenant_id(),
                PluginFile.owner == owner,
                PluginFile.version == version,
                PluginFile.path == path,
            )
        )
        if file is None:
            return None
        return FileMeta(
            path=file.path,
            sha256=file.sha256,
            size=file.size,
            content_type=file.content_type,
        )

    async def get(
        self, session: AsyncSession, owner: str, version: int, path: str
    ) -> StoredFile | None:
        row = (
            await session.execute(
                select(PluginFile, PluginBlob.data)
                .join(
                    PluginBlob,
                    (PluginBlob.tenant_id == PluginFile.tenant_id)
                    & (PluginBlob.sha256 == PluginFile.sha256),
                )
                .where(
                    PluginFile.tenant_id == require_tenant_id(),
                    PluginFile.owner == owner,
                    PluginFile.version == version,
                    PluginFile.path == path,
                )
            )
        ).one_or_none()
        if row is None:
            return None
        file, data = row
        return StoredFile(
            path=file.path,
            sha256=file.sha256,
            size=file.size,
            content_type=file.content_type,
            data=data,
        )

    async def all_of_version(
        self, session: AsyncSession, owner: str, version: int
    ) -> list[StoredFile]:
        """Every file of `owner`'s `version` with its bytes, by path."""
        rows = await session.execute(
            select(PluginFile, PluginBlob.data)
            .join(
                PluginBlob,
                (PluginBlob.tenant_id == PluginFile.tenant_id)
                & (PluginBlob.sha256 == PluginFile.sha256),
            )
            .where(
                PluginFile.tenant_id == require_tenant_id(),
                PluginFile.owner == owner,
                PluginFile.version == version,
            )
            .order_by(PluginFile.path)
        )
        return [
            StoredFile(
                path=file.path,
                sha256=file.sha256,
                size=file.size,
                content_type=file.content_type,
                data=data,
            )
            for file, data in rows.tuples()
        ]

    async def delete_version(
        self, session: AsyncSession, owner: str, version: int
    ) -> None:
        await self.lock(session)
        await session.execute(
            delete(PluginFile).where(
                PluginFile.tenant_id == require_tenant_id(),
                PluginFile.owner == owner,
                PluginFile.version == version,
            )
        )
        await self.sweep(session)

    async def delete_owner(self, session: AsyncSession, owner: str) -> None:
        """Delete every version of `owner`'s files."""
        await self.lock(session)
        await session.execute(
            delete(PluginFile).where(
                PluginFile.tenant_id == require_tenant_id(), PluginFile.owner == owner
            )
        )
        await self.sweep(session)

    async def delete_items_of_plugin(
        self, session: AsyncSession, plugin_id: str
    ) -> None:
        """Delete the files of every item the plug-in keeps, ahead of the
        items themselves going with it."""
        await self.lock(session)
        await session.execute(
            text(
                "DELETE FROM plugin_files WHERE tenant_id = :tenant AND owner IN "
                "(SELECT 'item:' || id FROM room_items "
                "WHERE tenant_id = :tenant AND plugin_id = :plugin)"
            ),
            {"tenant": require_tenant_id(), "plugin": plugin_id},
        )
        await _forget_item_files(
            session,
            "f.item_id IN (SELECT id FROM room_items WHERE tenant_id = :tenant "
            "AND plugin_id = :plugin)",
            {"plugin": plugin_id},
        )

    async def delete_item(self, session: AsyncSession, item_id: str) -> None:
        """Delete everything kept for the item: its versions, its files and
        the uploads on their way to it."""
        await self.lock(session)
        await session.execute(
            delete(PluginFile).where(
                PluginFile.tenant_id == require_tenant_id(),
                PluginFile.owner == item_owner(item_id),
            )
        )
        await _forget_item_files(session, "f.item_id = :item", {"item": item_id})
        await self.sweep(session)

    async def sweep(self, session: AsyncSession) -> None:
        """Delete the files of items that are gone and the uploads nobody
        finished, then the bytes no file points at."""
        await self.lock(session)
        tenant = {"tenant": require_tenant_id()}
        await _forget_item_files(
            session,
            "NOT EXISTS (SELECT 1 FROM room_items i "
            "WHERE i.tenant_id = f.tenant_id AND i.id = f.item_id)",
            {},
        )
        await session.execute(
            text(
                "WITH gone AS (DELETE FROM plugin_uploads f "
                "WHERE f.tenant_id = :tenant AND f.expires_at < now() "
                "RETURNING f.object_key) " + _QUEUE_GONE
            ),
            tenant,
        )
        await session.execute(
            text(
                "DELETE FROM plugin_files f WHERE f.tenant_id = :tenant "
                "AND f.owner LIKE 'item:%' AND NOT EXISTS ("
                "SELECT 1 FROM room_items i WHERE i.tenant_id = f.tenant_id "
                "AND 'item:' || i.id = f.owner)"
            ),
            tenant,
        )
        await session.execute(
            text(
                "DELETE FROM plugin_blobs b WHERE b.tenant_id = :tenant "
                "AND NOT EXISTS (SELECT 1 FROM plugin_files f "
                "WHERE f.tenant_id = b.tenant_id AND f.sha256 = b.sha256) "
                "AND NOT EXISTS (SELECT 1 FROM plugin_item_files f "
                "WHERE f.tenant_id = b.tenant_id AND f.sha256 = b.sha256) "
                "AND NOT EXISTS (SELECT 1 FROM plugin_uploads f "
                "WHERE f.tenant_id = b.tenant_id AND f.sha256 = b.sha256) "
                "AND NOT EXISTS (SELECT 1 FROM plugin_versions v "
                "WHERE v.tenant_id = b.tenant_id AND v.source_sha256 = b.sha256)"
            ),
            tenant,
        )


class PluginVersionStore:
    async def next_version(self, session: AsyncSession, slug: str) -> int:
        """The number the next version uploaded for `slug` takes. The caller
        holds the workspace's file lock."""
        latest: int | None = await session.scalar(
            select(func.max(PluginVersion.version)).where(
                PluginVersion.tenant_id == require_tenant_id(),
                PluginVersion.slug == slug,
            )
        )
        return (latest or 0) + 1

    async def create(
        self, session: AsyncSession, version: PluginVersion
    ) -> PluginVersion:
        session.add(version)
        await session.flush()
        await session.refresh(version)
        return version

    async def get(
        self, session: AsyncSession, slug: str, version: int
    ) -> PluginVersion | None:
        found: PluginVersion | None = await session.scalar(
            select(PluginVersion).where(
                PluginVersion.tenant_id == require_tenant_id(),
                PluginVersion.slug == slug,
                PluginVersion.version == version,
            )
        )
        return found

    async def list_for_slug(
        self, session: AsyncSession, slug: str
    ) -> list[PluginVersion]:
        """The versions uploaded for `slug`, newest first."""
        return list(
            await session.scalars(
                select(PluginVersion)
                .where(
                    PluginVersion.tenant_id == require_tenant_id(),
                    PluginVersion.slug == slug,
                )
                .order_by(PluginVersion.version.desc())
            )
        )

    async def first_for_slug(
        self, session: AsyncSession, slug: str
    ) -> PluginVersion | None:
        """The oldest version there is for `slug`: whoever uploaded it made
        the plug-in."""
        found: PluginVersion | None = await session.scalar(
            select(PluginVersion)
            .where(
                PluginVersion.tenant_id == require_tenant_id(),
                PluginVersion.slug == slug,
            )
            .order_by(PluginVersion.version)
            .limit(1)
        )
        return found

    async def drafts(self, session: AsyncSession) -> list[PluginVersion]:
        """The newest version of each slug that has versions and no plug-in
        installed, by slug."""
        tenant_id = require_tenant_id()
        newest = (
            select(PluginVersion.slug, func.max(PluginVersion.version).label("version"))
            .where(PluginVersion.tenant_id == tenant_id)
            .group_by(PluginVersion.slug)
            .subquery()
        )
        return list(
            await session.scalars(
                select(PluginVersion)
                .join(
                    newest,
                    (newest.c.slug == PluginVersion.slug)
                    & (newest.c.version == PluginVersion.version),
                )
                .where(
                    PluginVersion.tenant_id == tenant_id,
                    PluginVersion.slug.not_in(
                        select(Plugin.slug).where(Plugin.tenant_id == tenant_id)
                    ),
                )
                .order_by(PluginVersion.slug)
            )
        )

    async def count_for_slug(self, session: AsyncSession, slug: str) -> int:
        count: int | None = await session.scalar(
            select(func.count())
            .select_from(PluginVersion)
            .where(
                PluginVersion.tenant_id == require_tenant_id(),
                PluginVersion.slug == slug,
            )
        )
        return count or 0

    async def delete(self, session: AsyncSession, slug: str, version: int) -> bool:
        """Delete the version's row, queueing any source object for deletion;
        False where there was none."""
        row = (
            await session.execute(
                delete(PluginVersion)
                .where(
                    PluginVersion.tenant_id == require_tenant_id(),
                    PluginVersion.slug == slug,
                    PluginVersion.version == version,
                )
                .returning(PluginVersion.version, PluginVersion.source_object_key)
            )
        ).one_or_none()
        if row is None:
            return False
        _, object_key = row
        if object_key is not None:
            await session.execute(
                text(
                    "INSERT INTO plugin_object_deletions (tenant_id, object_key) "
                    "VALUES (:tenant, :key) ON CONFLICT DO NOTHING"
                ),
                {"tenant": require_tenant_id(), "key": object_key},
            )
        return True

    async def delete_slug(self, session: AsyncSession, slug: str) -> None:
        await session.execute(
            text(
                "WITH gone AS ("
                "DELETE FROM plugin_versions "
                "WHERE tenant_id = :tenant AND slug = :slug "
                "RETURNING source_object_key AS object_key) " + _QUEUE_GONE
            ),
            {"tenant": require_tenant_id(), "slug": slug},
        )


class PluginLookStore:
    async def get(self, session: AsyncSession, slug: str) -> PluginLook | None:
        found: PluginLook | None = await session.scalar(
            select(PluginLook).where(
                PluginLook.tenant_id == require_tenant_id(), PluginLook.slug == slug
            )
        )
        return found

    async def all_by_slug(self, session: AsyncSession) -> dict[str, PluginLook]:
        return {
            look.slug: look
            for look in await session.scalars(
                select(PluginLook).where(PluginLook.tenant_id == require_tenant_id())
            )
        }

    async def ensure(self, session: AsyncSession, slug: str) -> PluginLook:
        """The look of `slug`, made empty where it had none."""
        look = await self.get(session, slug)
        if look is None:
            look = PluginLook(tenant_id=require_tenant_id(), slug=slug)
            session.add(look)
            await session.flush()
            await session.refresh(look)
        return look

    async def delete(self, session: AsyncSession, slug: str) -> None:
        await session.execute(
            delete(PluginLook).where(
                PluginLook.tenant_id == require_tenant_id(), PluginLook.slug == slug
            )
        )
