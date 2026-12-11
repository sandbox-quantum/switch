"""Content-addressed blob storage abstraction for skill files.

Skills store their file manifest in ``skill_files`` (path, size, content type,
SHA-256) and delegate raw file bytes to a :class:`SkillBlobStore`. The default
implementation stores bytes in Postgres (``skill_blobs``) so local-server and
self-hosted deployments need no external bucket; an S3 backend can be plugged
behind this protocol without reshaping ``skills`` or ``skill_files``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from typing import Protocol

from sqlalchemy import delete, exists, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import SkillBlob, SkillFile, require_tenant_id


class SkillBlobStore(Protocol):
    async def put_blob(self, session: AsyncSession, data: bytes) -> tuple[str, int]:
        """Store raw bytes idempotently and return ``(sha256_hex, size_bytes)``."""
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


class PostgresSkillBlobStore:
    """Default ``SkillBlobStore`` backed by the RLS-protected ``skill_blobs`` table."""

    async def put_blob(self, session: AsyncSession, data: bytes) -> tuple[str, int]:
        digest = hashlib.sha256(data).hexdigest()
        size = len(data)
        stmt = (
            pg_insert(SkillBlob)
            .values(
                tenant_id=require_tenant_id(),
                content_sha256=digest,
                data=data,
                size_bytes=size,
            )
            .on_conflict_do_update(
                index_elements=["tenant_id", "content_sha256"],
                set_={"size_bytes": size},
            )
        )
        await session.execute(stmt)
        return digest, size

    async def get_blob(
        self, session: AsyncSession, content_sha256: str
    ) -> bytes | None:
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(SkillBlob.data).where(
                SkillBlob.tenant_id == tenant_id,
                SkillBlob.content_sha256 == content_sha256,
            )
        )
        row = result.scalar_one_or_none()
        return bytes(row) if row is not None else None

    async def get_blobs(
        self, session: AsyncSession, content_sha256s: Iterable[str]
    ) -> dict[str, bytes]:
        hashes = list(dict.fromkeys(content_sha256s))
        if not hashes:
            return {}
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(SkillBlob.content_sha256, SkillBlob.data).where(
                SkillBlob.tenant_id == tenant_id,
                SkillBlob.content_sha256.in_(hashes),
            )
        )
        return {row[0]: bytes(row[1]) for row in result.all()}

    async def delete_unreferenced_blobs(
        self, session: AsyncSession, candidate_sha256s: Iterable[str]
    ) -> int:
        hashes = list(dict.fromkeys(candidate_sha256s))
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
                        .returning(SkillBlob.content_sha256)
                    )
                    deleted += len(result.all())
            except IntegrityError:
                continue
        return deleted
