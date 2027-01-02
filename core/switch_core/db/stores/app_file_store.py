"""The files Switch keeps for a workspace's apps, and the versions of
hosted apps' packages.

A file is a `app_files` row naming its owner (`ui:<app slug>`,
`look:<app slug>` or `item:<room item id>`), version and path, and pointing at its bytes in
`app_blobs` by SHA-256, kept once however many files share them. The files
of an item of kind `files` (`app_item_file_store.py`) point at the same
bytes, where theirs are not in the object store. Nothing
but these stores deletes them: an owner's files go when the owner does
(`AppStore.delete`, `RoomItemStore.delete`), and `sweep` then deletes the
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
    App,
    AppBlob,
    AppFile,
    AppLook,
    AppVersion,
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
    """The owner of the cover image a workspace gave app `slug`."""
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
    "INSERT INTO app_object_deletions (tenant_id, object_key) "
    "SELECT :tenant, object_key FROM gone WHERE object_key IS NOT NULL "
    "ON CONFLICT DO NOTHING"
)


async def _forget_item_files(
    session: AsyncSession, where: str, params: dict[str, Any]
) -> None:
    """Delete the files, and the uploads on their way, of the items `where`
    names (as `f.item_id`), queueing their objects for deletion."""
    for table in ("app_item_files", "app_uploads"):
        await session.execute(
            text(
                f"WITH gone AS (DELETE FROM {table} f "
                f"WHERE f.tenant_id = :tenant AND {where} "
                "RETURNING f.object_key) " + _QUEUE_GONE
            ),
            {"tenant": require_tenant_id(), **params},
        )


class AppFileStore:
    async def lock(self, session: AsyncSession) -> None:
        """Hold the bound workspace's app file writes until the
        transaction ends."""
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"app-files:{require_tenant_id()}"},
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
        blob_rows: list[dict[str, Any]] = [
            {
                "tenant_id": tenant_id,
                "sha256": digest,
                "size": len(data),
                "data": data,
            }
            for digest, data in blobs.items()
        ]
        # Chunked multi-row inserts avoid N sequential round-trips per upload.
        for start in range(0, len(blob_rows), 200):
            chunk = blob_rows[start : start + 200]
            await session.execute(
                insert(AppBlob)
                .values(chunk)
                .on_conflict_do_nothing(
                    index_elements=[AppBlob.tenant_id, AppBlob.sha256]
                )
            )
        for start in range(0, len(rows), 500):
            await session.execute(insert(AppFile), rows[start : start + 500])

    async def put_version_from_refs(
        self,
        session: AsyncSession,
        owner: str,
        version: int,
        *,
        existing_refs: list[FileMeta],
        new_files: list[NewFile],
    ) -> None:
        """Store `owner`'s `version` reusing already-stored blob digests for
        unchanged files (`existing_refs`) without re-reading their BYTEA."""
        await self.lock(session)
        tenant_id = require_tenant_id()
        blobs: dict[str, bytes] = {}
        rows: list[dict[str, Any]] = [
            {
                "tenant_id": tenant_id,
                "owner": owner,
                "version": version,
                "path": ref.path,
                "sha256": ref.sha256,
                "size": ref.size,
                "content_type": ref.content_type,
            }
            for ref in existing_refs
        ]
        for file in new_files:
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
        blob_rows = [
            {
                "tenant_id": tenant_id,
                "sha256": digest,
                "size": len(data),
                "data": data,
            }
            for digest, data in blobs.items()
        ]
        for start in range(0, len(blob_rows), 200):
            await session.execute(
                insert(AppBlob)
                .values(blob_rows[start : start + 200])
                .on_conflict_do_nothing(
                    index_elements=[AppBlob.tenant_id, AppBlob.sha256]
                )
            )
        for start in range(0, len(rows), 500):
            await session.execute(insert(AppFile), rows[start : start + 500])

    async def workspace_blob_bytes(self, session: AsyncSession) -> int:
        """Total bytes stored in `app_blobs` for the bound workspace."""
        total = await session.scalar(
            select(func.coalesce(func.sum(AppBlob.size), 0)).where(
                AppBlob.tenant_id == require_tenant_id()
            )
        )
        return int(total or 0)

    async def put_blob(self, session: AsyncSession, data: bytes) -> str:
        """Keep `data` once for the bound workspace; its SHA-256. The caller
        holds the file lock and points a file at it before committing."""
        digest = hashlib.sha256(data).hexdigest()
        await session.execute(
            insert(AppBlob)
            .values(
                tenant_id=require_tenant_id(),
                sha256=digest,
                size=len(data),
                data=data,
            )
            .on_conflict_do_nothing(
                index_elements=[AppBlob.tenant_id, AppBlob.sha256]
            )
        )
        return digest

    async def blob(self, session: AsyncSession, sha256: str) -> bytes | None:
        data: bytes | None = await session.scalar(
            select(AppBlob.data).where(
                AppBlob.tenant_id == require_tenant_id(),
                AppBlob.sha256 == sha256,
            )
        )
        return data

    async def latest_version(self, session: AsyncSession, owner: str) -> int | None:
        latest: int | None = await session.scalar(
            select(func.max(AppFile.version)).where(
                AppFile.tenant_id == require_tenant_id(), AppFile.owner == owner
            )
        )
        return latest

    async def list_version(
        self, session: AsyncSession, owner: str, version: int
    ) -> list[FileMeta]:
        """Metadata for every file of `owner`'s `version`, without reading blob bytes."""
        rows = await session.scalars(
            select(AppFile)
            .where(
                AppFile.tenant_id == require_tenant_id(),
                AppFile.owner == owner,
                AppFile.version == version,
            )
            .order_by(AppFile.path)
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
        file: AppFile | None = await session.scalar(
            select(AppFile).where(
                AppFile.tenant_id == require_tenant_id(),
                AppFile.owner == owner,
                AppFile.version == version,
                AppFile.path == path,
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
                select(AppFile, AppBlob.data)
                .join(
                    AppBlob,
                    (AppBlob.tenant_id == AppFile.tenant_id)
                    & (AppBlob.sha256 == AppFile.sha256),
                )
                .where(
                    AppFile.tenant_id == require_tenant_id(),
                    AppFile.owner == owner,
                    AppFile.version == version,
                    AppFile.path == path,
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
            select(AppFile, AppBlob.data)
            .join(
                AppBlob,
                (AppBlob.tenant_id == AppFile.tenant_id)
                & (AppBlob.sha256 == AppFile.sha256),
            )
            .where(
                AppFile.tenant_id == require_tenant_id(),
                AppFile.owner == owner,
                AppFile.version == version,
            )
            .order_by(AppFile.path)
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
            delete(AppFile).where(
                AppFile.tenant_id == require_tenant_id(),
                AppFile.owner == owner,
                AppFile.version == version,
            )
        )
        await self.sweep(session)

    async def delete_owner(self, session: AsyncSession, owner: str) -> None:
        """Delete every version of `owner`'s files."""
        await self.lock(session)
        await session.execute(
            delete(AppFile).where(
                AppFile.tenant_id == require_tenant_id(), AppFile.owner == owner
            )
        )
        await self.sweep(session)

    async def delete_items_of_app(
        self, session: AsyncSession, app_id: str
    ) -> None:
        """Delete the files of every item the app keeps, ahead of the
        items themselves going with it."""
        await self.lock(session)
        await session.execute(
            text(
                "DELETE FROM app_files WHERE tenant_id = :tenant AND owner IN "
                "(SELECT 'item:' || id FROM room_items "
                "WHERE tenant_id = :tenant AND app_id = :app)"
            ),
            {"tenant": require_tenant_id(), "app": app_id},
        )
        await _forget_item_files(
            session,
            "f.item_id IN (SELECT id FROM room_items WHERE tenant_id = :tenant "
            "AND app_id = :app)",
            {"app": app_id},
        )

    async def delete_item(self, session: AsyncSession, item_id: str) -> None:
        """Delete everything kept for the item: its versions, its files and
        the uploads on their way to it."""
        await self.lock(session)
        await session.execute(
            delete(AppFile).where(
                AppFile.tenant_id == require_tenant_id(),
                AppFile.owner == item_owner(item_id),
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
                "WITH gone AS (DELETE FROM app_uploads f "
                "WHERE f.tenant_id = :tenant AND f.expires_at < now() "
                "RETURNING f.object_key) " + _QUEUE_GONE
            ),
            tenant,
        )
        await session.execute(
            text(
                "DELETE FROM app_files f WHERE f.tenant_id = :tenant "
                "AND f.owner LIKE 'item:%' AND NOT EXISTS ("
                "SELECT 1 FROM room_items i WHERE i.tenant_id = f.tenant_id "
                "AND 'item:' || i.id = f.owner)"
            ),
            tenant,
        )
        await session.execute(
            text(
                "DELETE FROM app_blobs b WHERE b.tenant_id = :tenant "
                "AND NOT EXISTS (SELECT 1 FROM app_files f "
                "WHERE f.tenant_id = b.tenant_id AND f.sha256 = b.sha256) "
                "AND NOT EXISTS (SELECT 1 FROM app_item_files f "
                "WHERE f.tenant_id = b.tenant_id AND f.sha256 = b.sha256) "
                "AND NOT EXISTS (SELECT 1 FROM app_uploads f "
                "WHERE f.tenant_id = b.tenant_id AND f.sha256 = b.sha256) "
                "AND NOT EXISTS (SELECT 1 FROM app_versions v "
                "WHERE v.tenant_id = b.tenant_id AND v.source_sha256 = b.sha256)"
            ),
            tenant,
        )


class AppVersionStore:
    async def next_version(self, session: AsyncSession, slug: str) -> int:
        """The strictly monotonic number the next version uploaded for `slug`
        takes (deleted version numbers are never reused). The caller holds the
        workspace's file lock."""
        tenant_id = require_tenant_id()
        latest: int | None = await session.scalar(
            select(func.max(AppVersion.version)).where(
                AppVersion.tenant_id == tenant_id,
                AppVersion.slug == slug,
            )
        )
        look: AppLook | None = await session.scalar(
            select(AppLook).where(
                AppLook.tenant_id == tenant_id,
                AppLook.slug == slug,
            )
        )
        floor = look.next_version_number if look is not None else 1
        number = max((latest or 0) + 1, floor)
        if look is None:
            look = AppLook(
                tenant_id=tenant_id,
                slug=slug,
                next_version_number=number + 1,
            )
            session.add(look)
            await session.flush()
        else:
            look.next_version_number = number + 1
            await session.flush()
        return number

    async def first_versions_for_slugs(
        self, session: AsyncSession, slugs: list[str]
    ) -> dict[str, AppVersion]:
        """Oldest version for each slug in one query (eliminates list N+1)."""
        if not slugs:
            return {}
        tenant_id = require_tenant_id()
        oldest = (
            select(AppVersion.slug, func.min(AppVersion.version).label("version"))
            .where(AppVersion.tenant_id == tenant_id, AppVersion.slug.in_(slugs))
            .group_by(AppVersion.slug)
            .subquery()
        )
        rows = await session.scalars(
            select(AppVersion)
            .join(
                oldest,
                (oldest.c.slug == AppVersion.slug)
                & (oldest.c.version == AppVersion.version),
            )
            .where(AppVersion.tenant_id == tenant_id)
        )
        return {row.slug: row for row in rows}

    async def versions_with_source(
        self, session: AsyncSession, pairs: list[tuple[str, int]]
    ) -> set[tuple[str, int]]:
        """Subset of `(slug, version)` pairs that carry saved source, in one query."""
        if not pairs:
            return set()
        tenant_id = require_tenant_id()
        slugs = list({slug for slug, _ in pairs})
        wanted = set(pairs)
        rows = await session.execute(
            select(AppVersion.slug, AppVersion.version).where(
                AppVersion.tenant_id == tenant_id,
                AppVersion.slug.in_(slugs),
                (AppVersion.source_object_key.is_not(None))
                | (AppVersion.source_sha256.is_not(None)),
            )
        )
        return {
            (slug, ver) for slug, ver in rows.tuples() if (slug, ver) in wanted
        }

    async def create(
        self, session: AsyncSession, version: AppVersion
    ) -> AppVersion:
        session.add(version)
        await session.flush()
        await session.refresh(version)
        return version

    async def get(
        self, session: AsyncSession, slug: str, version: int
    ) -> AppVersion | None:
        found: AppVersion | None = await session.scalar(
            select(AppVersion).where(
                AppVersion.tenant_id == require_tenant_id(),
                AppVersion.slug == slug,
                AppVersion.version == version,
            )
        )
        return found

    async def list_for_slug(
        self, session: AsyncSession, slug: str
    ) -> list[AppVersion]:
        """The versions uploaded for `slug`, newest first."""
        return list(
            await session.scalars(
                select(AppVersion)
                .where(
                    AppVersion.tenant_id == require_tenant_id(),
                    AppVersion.slug == slug,
                )
                .order_by(AppVersion.version.desc())
            )
        )

    async def first_for_slug(
        self, session: AsyncSession, slug: str
    ) -> AppVersion | None:
        """The oldest version there is for `slug`: whoever uploaded it made
        the app."""
        found: AppVersion | None = await session.scalar(
            select(AppVersion)
            .where(
                AppVersion.tenant_id == require_tenant_id(),
                AppVersion.slug == slug,
            )
            .order_by(AppVersion.version)
            .limit(1)
        )
        return found

    async def drafts(self, session: AsyncSession) -> list[AppVersion]:
        """The newest version of each slug that has versions and no app
        installed, by slug."""
        tenant_id = require_tenant_id()
        newest = (
            select(AppVersion.slug, func.max(AppVersion.version).label("version"))
            .where(AppVersion.tenant_id == tenant_id)
            .group_by(AppVersion.slug)
            .subquery()
        )
        return list(
            await session.scalars(
                select(AppVersion)
                .join(
                    newest,
                    (newest.c.slug == AppVersion.slug)
                    & (newest.c.version == AppVersion.version),
                )
                .where(
                    AppVersion.tenant_id == tenant_id,
                    AppVersion.slug.not_in(
                        select(App.slug).where(App.tenant_id == tenant_id)
                    ),
                )
                .order_by(AppVersion.slug)
            )
        )

    async def count_for_slug(self, session: AsyncSession, slug: str) -> int:
        count: int | None = await session.scalar(
            select(func.count())
            .select_from(AppVersion)
            .where(
                AppVersion.tenant_id == require_tenant_id(),
                AppVersion.slug == slug,
            )
        )
        return count or 0

    async def delete(self, session: AsyncSession, slug: str, version: int) -> bool:
        """Delete the version's row, queueing any source object for deletion;
        False where there was none."""
        row = (
            await session.execute(
                delete(AppVersion)
                .where(
                    AppVersion.tenant_id == require_tenant_id(),
                    AppVersion.slug == slug,
                    AppVersion.version == version,
                )
                .returning(AppVersion.version, AppVersion.source_object_key)
            )
        ).one_or_none()
        if row is None:
            return False
        _, object_key = row
        if object_key is not None:
            await session.execute(
                text(
                    "INSERT INTO app_object_deletions (tenant_id, object_key) "
                    "VALUES (:tenant, :key) ON CONFLICT DO NOTHING"
                ),
                {"tenant": require_tenant_id(), "key": object_key},
            )
        return True

    async def delete_slug(self, session: AsyncSession, slug: str) -> None:
        await session.execute(
            text(
                "WITH gone AS ("
                "DELETE FROM app_versions "
                "WHERE tenant_id = :tenant AND slug = :slug "
                "RETURNING source_object_key AS object_key) " + _QUEUE_GONE
            ),
            {"tenant": require_tenant_id(), "slug": slug},
        )


class AppLookStore:
    async def get(self, session: AsyncSession, slug: str) -> AppLook | None:
        found: AppLook | None = await session.scalar(
            select(AppLook).where(
                AppLook.tenant_id == require_tenant_id(), AppLook.slug == slug
            )
        )
        return found

    async def all_by_slug(self, session: AsyncSession) -> dict[str, AppLook]:
        return {
            look.slug: look
            for look in await session.scalars(
                select(AppLook).where(AppLook.tenant_id == require_tenant_id())
            )
        }

    async def ensure(self, session: AsyncSession, slug: str) -> AppLook:
        """The look of `slug`, made empty where it had none."""
        look = await self.get(session, slug)
        if look is None:
            look = AppLook(tenant_id=require_tenant_id(), slug=slug)
            session.add(look)
            await session.flush()
            await session.refresh(look)
        return look

    async def delete(self, session: AsyncSession, slug: str) -> None:
        await session.execute(
            delete(AppLook).where(
                AppLook.tenant_id == require_tenant_id(), AppLook.slug == slug
            )
        )
