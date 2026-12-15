"""Content-addressed blob storage abstraction for skill files.

Skills store their file manifest in ``skill_files`` (path, size, content type,
SHA-256) and delegate raw file bytes to a :class:`SkillBlobStore`. The
``skill_blobs`` row is always present as the per-tenant index entry and row
lock; ``storage`` records whether the bytes live inline in ``data`` (``'db'``)
or in an external object store (``'s3'``).
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from typing import Protocol

from sqlalchemy import delete, exists, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import SkillBlob, SkillFile, require_tenant_id

_MAX_PUT_CONFLICT_ROUNDS = 3


class SkillBlobStorageUnavailableError(RuntimeError):
    """Raised when skill blob storage cannot be reached or is not configured for a row."""


class SkillBlobConflictError(RuntimeError):
    """Raised when concurrent blob writes/deletes exhaust conflict retries."""


class SkillBlobStore(Protocol):
    async def put_blob(self, session: AsyncSession, data: bytes) -> tuple[str, int]:
        """Store raw bytes idempotently and return ``(sha256_hex, size_bytes)``."""
        ...

    async def put_blobs(
        self, session: AsyncSession, items: Sequence[bytes]
    ) -> list[tuple[str, int]]:
        """Store multiple raw byte payloads idempotently in digest order.

        Returns ``[(sha256_hex, size_bytes), ...]`` matching the order of ``items``.
        """
        ...

    async def get_blob(
        self, session: AsyncSession, content_sha256: str
    ) -> bytes | None:
        """Fetch raw bytes for ``content_sha256`` in the active tenant, or None."""
        ...

    async def get_blobs(
        self, session: AsyncSession, content_sha256s: Iterable[str]
    ) -> dict[str, bytes]:
        """Batch-fetch raw bytes keyed by ``content_sha256`` in the active tenant."""
        ...

    async def delete_unreferenced_blobs(
        self, session: AsyncSession, candidate_sha256s: Iterable[str]
    ) -> int:
        """Delete any blob in ``candidate_sha256s`` no longer referenced by ``skill_files``."""
        ...


class DefaultSkillBlobStore:
    """``SkillBlobStore`` backed by ``skill_blobs`` (database-only without an object client).

    Handles ``db`` rows directly and raises :class:`SkillBlobStorageUnavailableError`
    if asked to read an ``s3`` row when no object client is configured, so an
    unconfigured process never silently treats an S3-backed blob as empty.
    """

    async def put_blob(self, session: AsyncSession, data: bytes) -> tuple[str, int]:
        results = await self.put_blobs(session, [data])
        return results[0]

    async def put_blobs(
        self, session: AsyncSession, items: Sequence[bytes]
    ) -> list[tuple[str, int]]:
        if not items:
            return []

        tenant_id = require_tenant_id()
        results: list[tuple[str, int]] = []
        by_digest: dict[str, bytes] = {}
        for raw in items:
            digest = hashlib.sha256(raw).hexdigest()
            size = len(raw)
            results.append((digest, size))
            by_digest.setdefault(digest, raw)

        # Acquire rows in sorted digest order so concurrent saves sharing files
        # cannot deadlock on each other's row locks.
        for digest in sorted(by_digest):
            raw = by_digest[digest]
            size = len(raw)
            await self._insert_or_lock_db_row(session, tenant_id, digest, raw, size)

        return results

    async def _insert_or_lock_db_row(
        self,
        session: AsyncSession,
        tenant_id: str,
        digest: str,
        raw: bytes,
        size: int,
    ) -> None:
        insert_stmt = (
            pg_insert(SkillBlob)
            .values(
                tenant_id=tenant_id,
                content_sha256=digest,
                storage="db",
                data=raw,
                size_bytes=size,
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "content_sha256"],
            )
            .returning(SkillBlob.content_sha256)
        )
        lock_stmt = (
            select(SkillBlob.storage)
            .where(
                SkillBlob.tenant_id == tenant_id,
                SkillBlob.content_sha256 == digest,
            )
            .with_for_update(read=True, key_share=True)
        )
        for _ in range(_MAX_PUT_CONFLICT_ROUNDS):
            inserted = (await session.execute(insert_stmt)).scalar_one_or_none()
            if inserted is not None:
                return
            locked = (await session.execute(lock_stmt)).scalar_one_or_none()
            if locked is not None:
                return
        raise SkillBlobConflictError(
            "This skill is being updated by another request. Try again."
        )

    async def get_blob(
        self, session: AsyncSession, content_sha256: str
    ) -> bytes | None:
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(SkillBlob.storage, SkillBlob.data).where(
                SkillBlob.tenant_id == tenant_id,
                SkillBlob.content_sha256 == content_sha256,
            )
        )
        row = result.one_or_none()
        if row is None:
            return None
        storage, data = row
        if storage == "db":
            return bytes(data) if data is not None else None
        raise SkillBlobStorageUnavailableError(
            f"Skill blob storage is unavailable: cannot read {storage!r} blob without an object client."
        )

    async def get_blobs(
        self, session: AsyncSession, content_sha256s: Iterable[str]
    ) -> dict[str, bytes]:
        hashes = list(dict.fromkeys(content_sha256s))
        if not hashes:
            return {}
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(SkillBlob.content_sha256, SkillBlob.storage, SkillBlob.data).where(
                SkillBlob.tenant_id == tenant_id,
                SkillBlob.content_sha256.in_(hashes),
            )
        )
        out: dict[str, bytes] = {}
        for digest, storage, data in result.all():
            if storage == "db":
                if data is not None:
                    out[digest] = bytes(data)
            else:
                raise SkillBlobStorageUnavailableError(
                    f"Skill blob storage is unavailable: cannot read {storage!r} blob without an object client."
                )
        return out

    async def delete_unreferenced_blobs(
        self, session: AsyncSession, candidate_sha256s: Iterable[str]
    ) -> int:
        hashes = sorted(dict.fromkeys(candidate_sha256s))
        if not hashes:
            return 0
        tenant_id = require_tenant_id()
        deleted = 0
        referenced = exists(
            select(1).where(
                SkillFile.tenant_id == tenant_id,
                SkillFile.content_sha256 == SkillBlob.content_sha256,
            )
        )
        for digest in hashes:
            # Guard each delete with a savepoint: `fk_skill_files_blob` (ON DELETE RESTRICT)
            # blocks deleting a blob if a concurrent transaction just referenced it.
            try:
                async with session.begin_nested():
                    result = await session.execute(
                        delete(SkillBlob)
                        .where(
                            SkillBlob.tenant_id == tenant_id,
                            SkillBlob.content_sha256 == digest,
                            ~referenced,
                        )
                        .returning(
                            SkillBlob.tenant_id,
                            SkillBlob.content_sha256,
                            SkillBlob.storage,
                        )
                    )
                    deleted += len(result.all())
            except IntegrityError:
                continue
        return deleted
