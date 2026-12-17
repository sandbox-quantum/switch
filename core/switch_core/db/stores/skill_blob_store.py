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
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from typing import Literal, Protocol

from sqlalchemy import delete, event, exists, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, SessionTransaction

from switch_core.db.models import SkillBlob, SkillFile, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.observability import metrics
from switch_core.observability.catalogue import (
    SKILL_STORAGE_CACHE_HITS,
    SKILL_STORAGE_DELETE_FAILURES,
    SKILL_STORAGE_DROPPED_DELETES,
    SKILL_STORAGE_S3_ERRORS,
)
from switch_core.skill_object_client import (
    ObjectClient,
    ObjectCorruptError,
    ObjectNotFoundError,
    ObjectStorageError,
    ObjectStorageUnavailableError,
    build_skill_object_key,
)

logger = logging.getLogger(__name__)

_MAX_PUT_CONFLICT_ROUNDS = 3
_DEFAULT_TX_DEADLINE_SECONDS = 10.0
_MAX_CONCURRENT_GETS = 16

_FOREIGN_KEY_VIOLATION = "23503"
_SESSION_DEADLINE_KEY = "_skill_s3_deadline"
_SESSION_DEADLINE_HOOK_KEY = "_skill_s3_deadline_hook"
_SESSION_OMISSIONS_KEY = "_skill_storage_omissions"
_SESSION_PENDING_DELETES_KEY = "_skill_pending_s3_deletes"
_SESSION_DELETE_HOOK_KEY = "_skill_s3_delete_hook"
_DEFAULT_DELETE_QUEUE_MAXSIZE = 10_000
_DEFAULT_DELETE_CONCURRENCY = 4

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


def _clear_session_deadline_on_commit(sync_session: Session) -> None:
    # A savepoint's release fires after_commit too; only the outermost commit ends the tx.
    if sync_session.in_nested_transaction():
        return
    sync_session.info.pop(_SESSION_DEADLINE_KEY, None)


def _clear_session_deadline_on_rollback(
    sync_session: Session, previous_transaction: SessionTransaction
) -> None:
    if previous_transaction.parent is None:
        sync_session.info.pop(_SESSION_DEADLINE_KEY, None)


def _ensure_deadline_hooks(session: AsyncSession) -> None:
    sync_session = session.sync_session
    if sync_session.info.get(_SESSION_DEADLINE_HOOK_KEY):
        return
    sync_session.info[_SESSION_DEADLINE_HOOK_KEY] = True
    event.listen(sync_session, "after_commit", _clear_session_deadline_on_commit)
    event.listen(
        sync_session, "after_soft_rollback", _clear_session_deadline_on_rollback
    )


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
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        delete_queue_maxsize: int = _DEFAULT_DELETE_QUEUE_MAXSIZE,
        delete_concurrency: int = _DEFAULT_DELETE_CONCURRENCY,
    ) -> None:
        self._write_mode: Literal["database", "s3"] = write_mode
        self._object_client = object_client
        self._key_prefix = key_prefix
        self._cache = _BlobCache(cache_max_bytes)
        self._tx_deadline_seconds = tx_deadline_seconds
        self._session_factory = session_factory
        self._delete_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue(
            maxsize=max(1, delete_queue_maxsize)
        )
        self._delete_concurrency = max(1, delete_concurrency)
        self._delete_worker_task: asyncio.Task[None] | None = None
        self._in_flight_deletes: set[asyncio.Task[None]] = set()
        self.dropped_deletes: int = 0
        self.delete_failures: int = 0
        self.corrupt_or_missing_omissions: int = 0

    def _enqueue_after_commit(self, notes: list[tuple[str, str]]) -> None:
        if not notes or self._object_client is None or self._session_factory is None:
            return
        for note in notes:
            try:
                self._delete_queue.put_nowait(note)
            except asyncio.QueueFull:
                self.dropped_deletes += 1
                metrics().increment(SKILL_STORAGE_DROPPED_DELETES, {})
                logger.warning(
                    "Skill blob S3 delete queue full; dropping delete for tenant=%s sha256=%s "
                    "(orphan will be removed by sweep)",
                    note[0],
                    note[1],
                )
        self._ensure_delete_worker()

    def _ensure_delete_worker(self) -> None:
        if self._delete_worker_task is not None and not self._delete_worker_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._delete_worker_task = loop.create_task(
            self._delete_worker_loop(), name="skill-blob-s3-delete-worker"
        )

    async def _delete_worker_loop(self) -> None:
        sem = asyncio.Semaphore(self._delete_concurrency)

        async def _run_one(tenant_id: str, digest: str) -> None:
            try:
                await self._delete_s3_object_with_placeholder(tenant_id, digest)
            finally:
                sem.release()
                self._delete_queue.task_done()

        while True:
            await sem.acquire()
            try:
                tenant_id, digest = await self._delete_queue.get()
            except BaseException:
                sem.release()
                raise
            task = asyncio.create_task(_run_one(tenant_id, digest))
            self._in_flight_deletes.add(task)
            task.add_done_callback(self._in_flight_deletes.discard)

    async def _delete_s3_object_with_placeholder(
        self, tenant_id: str, digest: str
    ) -> None:
        if self._object_client is None or self._session_factory is None:
            return
        insert_placeholder = (
            pg_insert(SkillBlob)
            .values(
                tenant_id=tenant_id,
                content_sha256=digest,
                storage="s3",
                data=None,
                size_bytes=0,
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "content_sha256"],
            )
            .returning(SkillBlob.content_sha256)
        )
        try:
            async with tenant_session(self._session_factory, tenant_id) as del_session:
                try:
                    # Keep an operator's idle_in_transaction_session_timeout from
                    # killing this transaction while S3 DELETE is in flight and
                    # releasing the placeholder lock early.
                    await del_session.execute(
                        text("SET LOCAL idle_in_transaction_session_timeout = 0")
                    )
                    try:
                        inserted = (
                            await del_session.execute(insert_placeholder)
                        ).scalar_one_or_none()
                    except IntegrityError as exc:
                        # Workspace was deleted before this queued note ran; its
                        # objects are removed by workspace/org deletion or sweep.
                        if (
                            getattr(exc.orig, "sqlstate", None)
                            == _FOREIGN_KEY_VIOLATION
                        ):
                            logger.debug(
                                "Dropping queued S3 delete for deleted workspace %s (%s)",
                                tenant_id,
                                digest,
                            )
                            return
                        raise
                    if inserted is None:
                        # A concurrent writer re-added this blob; leave the object intact.
                        return
                    key = build_skill_object_key(self._key_prefix, tenant_id, digest)
                    # Never cut off an object delete with a deadline: releasing the
                    # placeholder while a delete is still in flight could let it land
                    # after a subsequent re-upload.
                    failed = await self._object_client.delete_many([key], deadline=None)
                    if failed:
                        self.delete_failures += len(failed)
                        metrics().increment(
                            SKILL_STORAGE_DELETE_FAILURES, {}, float(len(failed))
                        )
                        logger.error(
                            "Failed to delete S3 skill object %s (left for sweep)",
                            key,
                        )
                finally:
                    # Always roll back so the placeholder row is never committed.
                    await del_session.rollback()
        except Exception as exc:
            self.delete_failures += 1
            metrics().increment(SKILL_STORAGE_DELETE_FAILURES, {})
            logger.error(
                "Error deleting S3 skill object for tenant=%s sha256=%s (left for sweep): %s",
                tenant_id,
                digest,
                exc,
            )

    async def drain_deletes(self, timeout: float | None = 5.0) -> int:
        """Wait for queued and in-flight S3 object deletes to finish, up to ``timeout`` seconds.

        On timeout, drops only items still waiting in the queue and never cancels
        a delete already in flight (cancelling would roll back its placeholder lock
        while S3 DELETE is still being sent). Returns the number of queued deletes dropped.
        """
        dropped = 0
        if not self._delete_queue.empty():
            self._ensure_delete_worker()
        if (
            self._delete_worker_task is not None
            or self._in_flight_deletes
            or not self._delete_queue.empty()
        ):
            try:
                if timeout is not None:
                    await asyncio.wait_for(self._delete_queue.join(), timeout=timeout)
                else:
                    await self._delete_queue.join()
            except TimeoutError:
                # Stop pulling new items from the queue, then drop only what is still queued.
                if (
                    self._delete_worker_task is not None
                    and not self._delete_worker_task.done()
                ):
                    self._delete_worker_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await self._delete_worker_task
                    self._delete_worker_task = None
                while not self._delete_queue.empty():
                    try:
                        self._delete_queue.get_nowait()
                        self._delete_queue.task_done()
                        dropped += 1
                    except asyncio.QueueEmpty:
                        break
                if dropped:
                    self.dropped_deletes += dropped
                    metrics().increment(
                        SKILL_STORAGE_DROPPED_DELETES, {}, float(dropped)
                    )
                logger.warning(
                    "Skill blob S3 delete queue did not drain within %.1fs; "
                    "dropped %d queued delete(s), leaving %d in-flight delete(s) to finish",
                    timeout or 0.0,
                    dropped,
                    len(self._in_flight_deletes),
                )
                return dropped
        if self._delete_worker_task is not None and not self._delete_worker_task.done():
            self._delete_worker_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._delete_worker_task
        self._delete_worker_task = None
        return dropped

    def _register_delete_hooks(self, session: AsyncSession) -> None:
        sync_session = session.sync_session
        if sync_session.info.get(_SESSION_DELETE_HOOK_KEY):
            return
        sync_session.info[_SESSION_DELETE_HOOK_KEY] = True

        def _on_commit(s: Session) -> None:
            # A savepoint's release fires after_commit too; only the outermost commit counts.
            if s.in_nested_transaction():
                return
            pending: list[tuple[DefaultSkillBlobStore, str, str]] = s.info.pop(
                _SESSION_PENDING_DELETES_KEY, []
            )
            if not pending:
                return
            by_store: dict[DefaultSkillBlobStore, list[tuple[str, str]]] = {}
            for store, tid, dig in pending:
                by_store.setdefault(store, []).append((tid, dig))
            for store, notes in by_store.items():
                store._enqueue_after_commit(notes)

        def _on_rollback(s: Session, previous_transaction: SessionTransaction) -> None:
            # Only the outermost transaction rolling back cancels the pending deletes.
            if previous_transaction.parent is None:
                s.info.pop(_SESSION_PENDING_DELETES_KEY, None)

        event.listen(sync_session, "after_commit", _on_commit)
        event.listen(sync_session, "after_soft_rollback", _on_rollback)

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
        s3_to_put: list[tuple[str, bytes]] = []
        for digest in sorted(by_digest):
            raw = by_digest[digest]
            size = len(raw)
            inserted, row_storage = await self._insert_or_lock_row(
                session,
                tenant_id,
                digest,
                storage=storage,
                data=raw if storage == "db" else None,
                size=size,
            )
            if (inserted and storage == "s3") or (
                row_storage == "s3" and self._object_client is not None
            ):
                s3_to_put.append((digest, raw))

        if s3_to_put:
            assert self._object_client is not None
            deadline = self._deadline_for(session)
            client = self._object_client

            async def _put_one(digest: str, raw: bytes) -> None:
                key = build_skill_object_key(self._key_prefix, tenant_id, digest)
                await client.put(key, raw, sha256_hex=digest, deadline=deadline)

            try:
                await asyncio.gather(
                    *(_put_one(digest, raw) for digest, raw in s3_to_put)
                )
            except ObjectStorageError as exc:
                metrics().increment(SKILL_STORAGE_S3_ERRORS, {"operation": "put"})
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
    ) -> tuple[bool, str]:
        """Insert a new ``skill_blobs`` row or lock the existing row ``FOR KEY SHARE``.

        Returns ``(inserted, row_storage)`` where ``row_storage`` is the row's
        ``storage`` column (either the newly inserted value or the value read
        under ``FOR KEY SHARE``).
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
                return True, storage
            locked = (await session.execute(lock_stmt)).scalar_one_or_none()
            if locked is not None:
                return False, str(locked)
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
                    metrics().increment(SKILL_STORAGE_CACHE_HITS, {})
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
                    except (ObjectNotFoundError, ObjectCorruptError) as exc:
                        logger.error(
                            "Unreadable S3 skill blob for tenant=%s sha256=%s: %s",
                            tenant_id,
                            digest,
                            exc,
                        )
                        self.corrupt_or_missing_omissions += 1
                        metrics().increment(
                            SKILL_STORAGE_S3_ERRORS, {"operation": "get"}
                        )
                        _record_storage_omission(session)
                        return digest, None
                    except ObjectStorageUnavailableError as exc:
                        metrics().increment(
                            SKILL_STORAGE_S3_ERRORS, {"operation": "get"}
                        )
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
                    self.corrupt_or_missing_omissions += 1
                    metrics().increment(SKILL_STORAGE_S3_ERRORS, {"operation": "get"})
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
                    self.corrupt_or_missing_omissions += 1
                    metrics().increment(SKILL_STORAGE_S3_ERRORS, {"operation": "get"})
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
                    rows = result.all()
                    deleted += len(rows)
                    for row_tenant_id, row_digest, row_storage in rows:
                        if row_storage == "s3":
                            self._register_delete_hooks(session)
                            pending: list[tuple[DefaultSkillBlobStore, str, str]] = (
                                session.info.setdefault(
                                    _SESSION_PENDING_DELETES_KEY, []
                                )
                            )
                            pending.append((self, str(row_tenant_id), str(row_digest)))
            except IntegrityError:
                continue
        return deleted
