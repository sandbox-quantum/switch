"""Content-addressed blob storage abstraction for skill files.

Skills store their file manifest in ``skill_files`` (path, size, content type,
SHA-256) and delegate raw file bytes to a :class:`SkillBlobStore`. The
``skill_blobs`` row is always present as the per-tenant index entry and row
lock; ``storage`` records whether the bytes live inline in ``data`` (``'db'``)
or in an external object store (``'s3'``).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal, Protocol

from sqlalchemy import delete, event, exists, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from switch_core.db.models import SkillBlob, SkillFile, require_tenant_id
from switch_core.skill_object_client import (
    ObjectClient,
    ObjectNotFoundError,
    ObjectStorageError,
    ObjectStorageUnavailableError,
    build_skill_object_key,
)

logger = logging.getLogger(__name__)

_MAX_PUT_CONFLICT_ROUNDS = 3
_DEFAULT_TX_DEADLINE_SECONDS = 10.0
_MAX_CONCURRENT_GETS = 16

_SESSION_DEADLINE_KEY = "_skill_s3_deadline"
_SESSION_DEADLINE_HOOK_KEY = "_skill_s3_deadline_hook"
_SESSION_OMISSIONS_KEY = "_skill_storage_omissions"

_deadline_override_seconds: ContextVar[float | None] = ContextVar(
    "_skill_storage_deadline_override_seconds", default=None
)


class SkillBlobStorageUnavailableError(RuntimeError):
    """Raised when skill blob storage cannot be reached or is not configured for a row."""


class SkillBlobConflictError(RuntimeError):
    """Raised when concurrent blob writes/deletes exhaust conflict retries."""


@contextmanager
def skill_storage_deadline_override(seconds: float) -> Iterator[None]:
    """Tighten the per-transaction S3 deadline for the duration of a block (e.g. ``GET /skills``)."""
    token = _deadline_override_seconds.set(seconds)
    try:
        yield
    finally:
        _deadline_override_seconds.reset(token)


def clear_storage_omissions(session: AsyncSession) -> None:
    """Clear any recorded missing/corrupt blob omissions on ``session``."""
    session.info.pop(_SESSION_OMISSIONS_KEY, None)


def consume_storage_omissions(session: AsyncSession) -> bool:
    """Return True if any ``s3`` blob was missing or corrupt during this session, and clear the flag."""
    return bool(session.info.pop(_SESSION_OMISSIONS_KEY, False))


def _record_storage_omission(session: AsyncSession) -> None:
    session.info[_SESSION_OMISSIONS_KEY] = True


def _clear_session_deadline(sync_session: Session, *_args: object) -> None:
    sync_session.info.pop(_SESSION_DEADLINE_KEY, None)


def _ensure_deadline_hooks(session: AsyncSession) -> None:
    sync_session = session.sync_session
    if sync_session.info.get(_SESSION_DEADLINE_HOOK_KEY):
        return
    sync_session.info[_SESSION_DEADLINE_HOOK_KEY] = True
    event.listen(sync_session, "after_commit", _clear_session_deadline)
    event.listen(sync_session, "after_rollback", _clear_session_deadline)
    event.listen(sync_session, "after_soft_rollback", _clear_session_deadline)


class _BlobCache:
    """Process-local LRU cache for verified, immutable skill file bytes."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max(0, max_bytes)
        self._entries: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._total_bytes = 0

    def get(self, tenant_id: str, digest: str) -> bytes | None:
        if self._max_bytes <= 0:
            return None
        key = (tenant_id, digest)
        val = self._entries.get(key)
        if val is not None:
            self._entries.move_to_end(key)
        return val

    def put(self, tenant_id: str, digest: str, data: bytes) -> None:
        if self._max_bytes <= 0:
            return
        size = len(data)
        if size > self._max_bytes:
            return
        key = (tenant_id, digest)
        existing = self._entries.pop(key, None)
        if existing is not None:
            self._total_bytes -= len(existing)
        while self._entries and self._total_bytes + size > self._max_bytes:
            _, evicted = self._entries.popitem(last=False)
            self._total_bytes -= len(evicted)
        self._entries[key] = data
        self._total_bytes += size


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
    """``SkillBlobStore`` backed by ``skill_blobs`` and an optional :class:`ObjectClient`.

    Reads follow each row's ``storage`` column (``'db'`` or ``'s3'``); writes
    follow ``write_mode``. With no ``object_client``, ``db`` rows work as before
    and reading an ``s3`` row raises :class:`SkillBlobStorageUnavailableError`
    so an unconfigured process never treats S3-backed content as missing.
    """

    def __init__(
        self,
        *,
        write_mode: Literal["database", "s3"] = "database",
        object_client: ObjectClient | None = None,
        key_prefix: str = "",
        cache_max_bytes: int = 0,
        tx_deadline_seconds: float = _DEFAULT_TX_DEADLINE_SECONDS,
    ) -> None:
        self._write_mode: Literal["database", "s3"] = write_mode
        self._object_client = object_client
        self._key_prefix = key_prefix
        self._cache = _BlobCache(cache_max_bytes)
        self._tx_deadline_seconds = tx_deadline_seconds

    @property
    def object_client(self) -> ObjectClient | None:
        return self._object_client

    @property
    def key_prefix(self) -> str:
        return self._key_prefix

    def _deadline_for(self, session: AsyncSession) -> float:
        _ensure_deadline_hooks(session)
        now = time.monotonic()
        tx_deadline = session.info.get(_SESSION_DEADLINE_KEY)
        if tx_deadline is None:
            tx_deadline = now + self._tx_deadline_seconds
            session.info[_SESSION_DEADLINE_KEY] = tx_deadline
        override = _deadline_override_seconds.get()
        if override is not None:
            return min(float(tx_deadline), now + override)
        return float(tx_deadline)

    async def put_blob(self, session: AsyncSession, data: bytes) -> tuple[str, int]:
        results = await self.put_blobs(session, [data])
        return results[0]

    async def put_blobs(
        self, session: AsyncSession, items: Sequence[bytes]
    ) -> list[tuple[str, int]]:
        if not items:
            return []

        storage: Literal["db", "s3"] = "s3" if self._write_mode == "s3" else "db"
        if storage == "s3" and self._object_client is None:
            raise SkillBlobStorageUnavailableError(
                "Skill blob storage is unavailable: S3 write mode requires an object client."
            )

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
        newly_inserted_s3: list[tuple[str, bytes]] = []
        for digest in sorted(by_digest):
            raw = by_digest[digest]
            size = len(raw)
            inserted = await self._insert_or_lock_row(
                session,
                tenant_id,
                digest,
                storage=storage,
                data=raw if storage == "db" else None,
                size=size,
            )
            if inserted and storage == "s3":
                newly_inserted_s3.append((digest, raw))

        if newly_inserted_s3:
            assert self._object_client is not None
            deadline = self._deadline_for(session)
            client = self._object_client

            async def _put_one(digest: str, raw: bytes) -> None:
                key = build_skill_object_key(self._key_prefix, tenant_id, digest)
                await client.put(key, raw, sha256_hex=digest, deadline=deadline)

            try:
                await asyncio.gather(
                    *(_put_one(digest, raw) for digest, raw in newly_inserted_s3)
                )
            except ObjectStorageError as exc:
                raise SkillBlobStorageUnavailableError(str(exc)) from exc

        return results

    async def _insert_or_lock_row(
        self,
        session: AsyncSession,
        tenant_id: str,
        digest: str,
        *,
        storage: Literal["db", "s3"],
        data: bytes | None,
        size: int,
    ) -> bool:
        """Insert a new ``skill_blobs`` row or lock the existing row ``FOR KEY SHARE``.

        Returns True if this transaction inserted the row, False if an existing row
        was locked instead.
        """
        insert_stmt = (
            pg_insert(SkillBlob)
            .values(
                tenant_id=tenant_id,
                content_sha256=digest,
                storage=storage,
                data=data,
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
                return True
            locked = (await session.execute(lock_stmt)).scalar_one_or_none()
            if locked is not None:
                return False
        raise SkillBlobConflictError(
            "This skill is being updated by another request. Try again."
        )

    async def get_blob(
        self, session: AsyncSession, content_sha256: str
    ) -> bytes | None:
        blobs = await self.get_blobs(session, [content_sha256])
        return blobs.get(content_sha256)

    async def get_blobs(
        self, session: AsyncSession, content_sha256s: Iterable[str]
    ) -> dict[str, bytes]:
        hashes = list(dict.fromkeys(content_sha256s))
        if not hashes:
            return {}
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(
                SkillBlob.content_sha256,
                SkillBlob.storage,
                SkillBlob.data,
                SkillBlob.size_bytes,
            ).where(
                SkillBlob.tenant_id == tenant_id,
                SkillBlob.content_sha256.in_(hashes),
            )
        )
        out: dict[str, bytes] = {}
        s3_misses: list[tuple[str, int]] = []
        for digest, storage, data, size_bytes in result.all():
            if storage == "db":
                if data is not None:
                    out[digest] = bytes(data)
            elif storage == "s3":
                if self._object_client is None:
                    raise SkillBlobStorageUnavailableError(
                        "Skill blob storage is unavailable: cannot read 's3' blob without an object client."
                    )
                cached = self._cache.get(tenant_id, digest)
                if cached is not None:
                    out[digest] = cached
                else:
                    s3_misses.append((digest, int(size_bytes)))
            else:
                raise SkillBlobStorageUnavailableError(
                    f"Skill blob storage is unavailable: unknown storage backend {storage!r}."
                )

        if s3_misses:
            assert self._object_client is not None
            deadline = self._deadline_for(session)
            client = self._object_client
            sem = asyncio.Semaphore(_MAX_CONCURRENT_GETS)

            async def _fetch_one(
                digest: str, expected_size: int
            ) -> tuple[str, bytes | None]:
                key = build_skill_object_key(self._key_prefix, tenant_id, digest)
                async with sem:
                    try:
                        raw = await client.get(
                            key,
                            max_bytes=expected_size + 1,
                            deadline=deadline,
                        )
                    except ObjectNotFoundError:
                        logger.error(
                            "Missing S3 skill blob for tenant=%s sha256=%s",
                            tenant_id,
                            digest,
                        )
                        _record_storage_omission(session)
                        return digest, None
                    except ObjectStorageUnavailableError as exc:
                        raise SkillBlobStorageUnavailableError(str(exc)) from exc

                if len(raw) != expected_size:
                    logger.error(
                        "Corrupt S3 skill blob size mismatch for tenant=%s sha256=%s "
                        "(expected=%d, got=%d)",
                        tenant_id,
                        digest,
                        expected_size,
                        len(raw),
                    )
                    _record_storage_omission(session)
                    return digest, None

                actual_digest = hashlib.sha256(raw).hexdigest()
                if actual_digest != digest:
                    logger.error(
                        "Corrupt S3 skill blob digest mismatch for tenant=%s expected=%s got=%s",
                        tenant_id,
                        digest,
                        actual_digest,
                    )
                    _record_storage_omission(session)
                    return digest, None

                self._cache.put(tenant_id, digest, raw)
                return digest, raw

            fetched = await asyncio.gather(
                *(_fetch_one(digest, size) for digest, size in s3_misses)
            )
            for digest, raw in fetched:
                if raw is not None:
                    out[digest] = raw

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
