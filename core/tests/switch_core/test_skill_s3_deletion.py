"""Tests for S3 skill blob deletion, concurrency, and purge erasure (Step 3: Test 2 & Test 6 purge)."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.organization_purge import PurgePlan
from switch_core.accounts.purge_elsewhere import PurgeElsewhere, TrustErasure
from switch_core.db.models import SkillBlob, Tenant, require_tenant_id
from switch_core.db.stores.skill_blob_store import (
    DefaultSkillBlobStore,
    SkillBlobStorageUnavailableError,
)
from switch_core.skill_object_client import (
    InMemoryObjectClient,
    ObjectStorageUnavailableError,
    build_skill_object_key,
)
from switch_core.skill_storage import (
    best_effort_delete_workspace_skill_objects,
    reset_skill_blob_store,
    set_skill_blob_store,
)
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.test_skills_sharing_races import _waiting_for_a_lock

# ── Test 2: Consistency & concurrency ────────────────────────────────────────


async def test_failed_put_leaves_no_row_and_rollback_leaves_orphan(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fail_put = True

    def _on_put(_key: str, _data: bytes) -> None:
        if fail_put:
            raise ObjectStorageUnavailableError("put failed")

    mem = InMemoryObjectClient(on_put=_on_put)
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="t2",
        session_factory=session_factory,
    )

    # 1) Failed put leaves no row after rollback.
    async with session_factory() as session:
        with pytest.raises(SkillBlobStorageUnavailableError):
            await store.put_blob(session, b"failed-put-bytes")
        await session.rollback()

    async with session_factory() as session:
        rows = (await session.scalars(select(SkillBlob.content_sha256))).all()
        assert rows == []
        assert mem.objects == {}

    # 2) Rollback after a successful put leaves an orphan object and no row.
    fail_put = False
    async with session_factory() as session:
        digest, _ = await store.put_blob(session, b"rolled-back-put-bytes")
        key = build_skill_object_key("t2", require_tenant_id(), digest)
        assert key in mem.objects
        await session.rollback()

    async with session_factory() as session:
        rows = (await session.scalars(select(SkillBlob.content_sha256))).all()
        assert rows == []
        assert key in mem.objects


async def test_delete_after_commit_only_and_failed_delete_leaves_orphan(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fail_delete = False

    def _on_delete(_keys: list[str]) -> None:
        if fail_delete:
            raise ObjectStorageUnavailableError("delete failed")

    mem = InMemoryObjectClient(on_delete=_on_delete)
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="t2",
        session_factory=session_factory,
    )

    async with session_factory() as session:
        digest1, _ = await store.put_blob(session, b"delete-me-1")
        digest2, _ = await store.put_blob(session, b"delete-me-2")
        await session.commit()

    key1 = build_skill_object_key("t2", require_tenant_id(), digest1)
    key2 = build_skill_object_key("t2", require_tenant_id(), digest2)
    assert key1 in mem.objects and key2 in mem.objects

    # Delete digest1: object stays until commit, then goes once drained.
    async with session_factory() as session:
        deleted = await store.delete_unreferenced_blobs(session, [digest1])
        assert deleted == 1
        assert key1 in mem.objects  # Not deleted before commit.
        await session.commit()
    await store.drain_deletes(timeout=5.0)
    assert key1 not in mem.objects
    assert key2 in mem.objects

    # Failed object delete leaves the object as an orphan and increments delete_failures.
    fail_delete = True
    async with session_factory() as session:
        deleted = await store.delete_unreferenced_blobs(session, [digest2])
        assert deleted == 1
        await session.commit()
    await store.drain_deletes(timeout=5.0)
    assert key2 in mem.objects
    assert store.delete_failures == 1


async def test_rolled_back_savepoint_note_deletes_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mem = InMemoryObjectClient()
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="t2",
        session_factory=session_factory,
    )

    async with session_factory() as session:
        digest, _ = await store.put_blob(session, b"survives-savepoint-rollback")
        await session.commit()
    key = build_skill_object_key("t2", require_tenant_id(), digest)

    # Delete inside an inner savepoint that rolls back, then commit outer tx.
    async with session_factory() as session:
        try:
            async with session.begin_nested():
                await store.delete_unreferenced_blobs(session, [digest])
                raise RuntimeError("abort savepoint")
        except RuntimeError:
            pass
        await session.commit()

    await store.drain_deletes(timeout=5.0)
    # Row still exists, so the placeholder conflicted and the object was kept.
    assert key in mem.objects
    async with session_factory() as session:
        assert await store.get_blob(session, digest) == b"survives-savepoint-rollback"


async def test_savepoint_release_does_not_enqueue_delete_or_clear_deadline_before_outer_commit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mem = InMemoryObjectClient()
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="t2-sp",
        session_factory=session_factory,
    )
    async with session_factory() as session:
        digest, _ = await store.put_blob(session, b"savepoint-release-check")
        await session.commit()
    key = build_skill_object_key("t2-sp", require_tenant_id(), digest)

    async with session_factory() as session:
        # Touch the S3 deadline inside the outer transaction.
        deadline_before = store._deadline_for(session)
        # delete_unreferenced_blobs uses begin_nested() internally; releasing
        # that savepoint must NOT clear the outer deadline or enqueue the delete.
        deleted = await store.delete_unreferenced_blobs(session, [digest])
        assert deleted == 1
        assert store._deadline_for(session) == deadline_before
        assert store._delete_queue.empty()
        assert key in mem.objects
        # Rolling back the outer transaction cancels the pending delete completely.
        await session.rollback()

    await store.drain_deletes(timeout=5.0)
    assert key in mem.objects


async def test_shutdown_drain_timeout_leaves_queued_object_as_orphan(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    delete_started = asyncio.Event()
    release_delete = asyncio.Event()

    async def _slow_delete(_keys: list[str]) -> None:
        delete_started.set()
        await release_delete.wait()

    mem = InMemoryObjectClient(on_delete=_slow_delete)
    # Concurrency 1: 1st delete is in-flight, 2nd stays queued when drain times out.
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="t2",
        session_factory=session_factory,
        delete_concurrency=1,
    )

    async with session_factory() as session:
        d1, _ = await store.put_blob(session, b"in-flight-at-shutdown")
        d2, _ = await store.put_blob(session, b"queued-at-shutdown")
        await session.commit()
    key1 = build_skill_object_key("t2", require_tenant_id(), d1)
    key2 = build_skill_object_key("t2", require_tenant_id(), d2)

    async with session_factory() as session:
        await store.delete_unreferenced_blobs(session, [d1])
        await session.commit()
    await asyncio.wait_for(delete_started.wait(), timeout=2.0)

    # Enqueue a second delete while the first is still in flight.
    async with session_factory() as session:
        await store.delete_unreferenced_blobs(session, [d2])
        await session.commit()

    # Drain times out: drops only the queued item (key2) and NEVER cancels the
    # in-flight delete (key1).
    dropped = await store.drain_deletes(timeout=0.05)
    assert dropped == 1
    assert store.dropped_deletes == 1
    assert len(store._in_flight_deletes) == 1

    # Releasing the in-flight delete lets it finish cleanly while key2 remains an orphan.
    release_delete.set()
    await asyncio.gather(*list(store._in_flight_deletes))
    assert key1 not in mem.objects
    assert key2 in mem.objects


async def test_put_blobs_retry_branch_when_deleter_commits_between_insert_and_lock(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Deterministic test of the retry branch in `put_blobs`:
    1) Row exists.
    2) Writer's `INSERT ... ON CONFLICT DO NOTHING` returns nothing.
    3) Hook commits a concurrent delete before writer's `FOR KEY SHARE` select.
    4) Writer's `FOR KEY SHARE` returns nothing -> loops to round 2 -> inserts row
       and puts the object.
    """
    mem = InMemoryObjectClient()
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="t2-retry",
        session_factory=session_factory,
    )
    payload = b"retry-branch-payload"
    async with session_factory() as s0:
        digest, _ = await store.put_blob(s0, payload)
        await s0.commit()
    key = build_skill_object_key("t2-retry", require_tenant_id(), digest)

    select_hook_fired = False

    async with session_factory() as writer_session:
        real_execute = writer_session.execute

        async def _intercepting_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal select_hook_fired
            sql = str(stmt)
            if not select_hook_fired and "SELECT skill_blobs.storage" in sql:
                select_hook_fired = True
                # Commit a separate deleter right before the FOR KEY SHARE select.
                async with session_factory() as deleter_session:
                    deleted = await store.delete_unreferenced_blobs(
                        deleter_session, [digest]
                    )
                    assert deleted == 1
                    await deleter_session.commit()
                # Also remove the object immediately so only the writer's round-2 put restores it.
                mem.objects.pop(key, None)
            return await real_execute(stmt, *args, **kwargs)

        writer_session.execute = _intercepting_execute  # type: ignore[method-assign]
        got_digest, got_size = await store.put_blob(writer_session, payload)
        assert got_digest == digest
        assert got_size == len(payload)
        await writer_session.commit()

    await store.drain_deletes(timeout=5.0)
    assert select_hook_fired is True
    assert key in mem.objects
    async with session_factory() as verify_session:
        assert await store.get_blob(verify_session, digest) == payload


async def test_put_blobs_insert_waits_for_uncommitted_delete_then_succeeds(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Section 3, Write (case 1): deleter holds an uncommitted DELETE on the row;
    writer's `INSERT ... ON CONFLICT DO NOTHING` waits for the deleter, then
    succeeds once the deleter commits and puts the object."""
    mem = InMemoryObjectClient()
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="t2-wait",
        session_factory=session_factory,
    )
    payload = b"uncommitted-delete-wait-payload"
    async with session_factory() as s0:
        digest, _ = await store.put_blob(s0, payload)
        await s0.commit()
    key = build_skill_object_key("t2-wait", require_tenant_id(), digest)

    writer_done = asyncio.Event()

    async with session_factory() as deleter:
        deleted = await store.delete_unreferenced_blobs(deleter, [digest])
        assert deleted == 1

        async def _writer() -> None:
            async with session_factory() as writer:
                await store.put_blob(writer, payload)
                await writer.commit()
            writer_done.set()

        writer_task = asyncio.create_task(_writer())
        await _waiting_for_a_lock(session_factory, sessions=1)
        assert not writer_done.is_set()

        await deleter.commit()
        await asyncio.wait_for(writer_task, timeout=5.0)

    await store.drain_deletes(timeout=5.0)
    assert key in mem.objects
    async with session_factory() as verify:
        assert await store.get_blob(verify, digest) == payload


async def test_placeholder_lock_serializes_delete_worker_against_reupload(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Closes 13.2: while the delete worker holds the uncommitted placeholder
    row and is deleting the old S3 object, a concurrent re-upload of the same
    bytes blocks on the placeholder, then inserts its row and puts fresh bytes
    only AFTER the delete finishes and the placeholder rolls back."""
    delete_in_flight = asyncio.Event()
    allow_delete_finish = asyncio.Event()

    async def _gated_delete(_keys: list[str]) -> None:
        delete_in_flight.set()
        await allow_delete_finish.wait()

    mem = InMemoryObjectClient(on_delete=_gated_delete)
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="t2-race",
        session_factory=session_factory,
    )
    payload = b"reupload-race-payload"

    async with session_factory() as s0:
        digest, _ = await store.put_blob(s0, payload)
        await s0.commit()
    key = build_skill_object_key("t2-race", require_tenant_id(), digest)

    # Trigger delete and wait until the worker holds the placeholder inside on_delete.
    async with session_factory() as deleter:
        await store.delete_unreferenced_blobs(deleter, [digest])
        await deleter.commit()

    await asyncio.wait_for(delete_in_flight.wait(), timeout=2.0)

    # Start a concurrent re-upload of the exact same bytes.
    reupload_done = asyncio.Event()

    async def _reupload() -> None:
        async with session_factory() as writer:
            await store.put_blob(writer, payload)
            await writer.commit()
        reupload_done.set()

    reupload_task = asyncio.create_task(_reupload())
    # Wait until Postgres confirms the re-upload session is blocked on our placeholder lock.
    await _waiting_for_a_lock(session_factory, sessions=1)
    assert not reupload_done.is_set()

    # Let the delete finish and roll back its placeholder.
    allow_delete_finish.set()
    await asyncio.wait_for(reupload_task, timeout=5.0)
    await store.drain_deletes(timeout=5.0)

    # Both row and object must be present and readable after the race.
    assert key in mem.objects
    async with session_factory() as verify:
        assert await store.get_blob(verify, digest) == payload


# ── Test 6 (purge half): Outside the store ───────────────────────────────────


async def test_purge_elsewhere_deletes_workspace_s3_objects_including_resumed_runs(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mem = InMemoryObjectClient()
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="purge-test",
        session_factory=session_factory,
    )
    set_skill_blob_store(store)
    try:
        ws_a = str(uuid.uuid4())
        ws_b = str(uuid.uuid4())
        async with session_factory() as session:
            session.add_all(
                [
                    Tenant(id=ws_a, name="org-a", slug=f"org-a-{ws_a[:8]}"),
                    Tenant(id=ws_b, name="org-b", slug=f"org-b-{ws_b[:8]}"),
                ]
            )
            await session.commit()

        with tenant_scope(ws_a):
            async with session_factory() as session:
                d_a1, _ = await store.put_blob(session, b"org-a-skill-1")
                d_a2, _ = await store.put_blob(session, b"org-a-skill-2")
                await session.commit()
        with tenant_scope(ws_b):
            async with session_factory() as session:
                d_b1, _ = await store.put_blob(session, b"org-b-skill-1")
                await session.commit()

        key_a1 = build_skill_object_key("purge-test", ws_a, d_a1)
        key_a2 = build_skill_object_key("purge-test", ws_a, d_a2)
        key_b1 = build_skill_object_key("purge-test", ws_b, d_b1)
        assert {key_a1, key_a2, key_b1} <= set(mem.objects)

        elsewhere = PurgeElsewhere(
            session_factory=session_factory,
            workos=None,
            trust=None,
            sign_in_issuer=None,
        )
        # 1) Normal purge of org A: deletes A's objects, leaves B's untouched.
        plan_a = PurgePlan(
            organization_id=str(uuid.uuid4()),
            slug="org-a",
            name="Org A",
            workos_organization_id=None,
            customer_id=None,
            resuming=False,
            workspaces=[],
            accounts=[],
            machines=[],
            detached_machines=[],
            removed_machines=[],
            workos_users={},
            trust_sessions=[],
            refusals=[],
            purged_workspace_ids=[ws_a],
        )
        outcome = await elsewhere.run(
            plan_a, request="test-purge", trust=TrustErasure(configured=False)
        )
        assert not outcome.failed
        assert outcome.skill_storage.configured is True
        assert outcome.skill_storage.deleted_by_workspace == {ws_a: 2}
        assert key_a1 not in mem.objects
        assert key_a2 not in mem.objects
        assert key_b1 in mem.objects

        # 2) Resumed purge (workspaces list empty, rows already gone, leftover object under prefix).
        await mem.put(key_a1, b"leftover-after-crash")
        resumed_plan = PurgePlan(
            organization_id=plan_a.organization_id,
            slug="org-a",
            name="Org A",
            workos_organization_id=None,
            customer_id=None,
            resuming=True,
            workspaces=[],
            accounts=[],
            machines=[],
            detached_machines=[],
            removed_machines=[],
            workos_users={},
            trust_sessions=[],
            refusals=[],
            purged_workspace_ids=[ws_a],
        )
        resumed_outcome = await elsewhere.run(
            resumed_plan, request="test-resume", trust=TrustErasure(configured=False)
        )
        assert not resumed_outcome.failed
        assert resumed_outcome.skill_storage.deleted_by_workspace == {ws_a: 1}
        assert key_a1 not in mem.objects
        assert key_b1 in mem.objects

        # 3) S3 failure on purge marks outcome.failed so operator knows to rerun.
        await mem.put(key_a2, b"fails-to-delete")

        def _boom(_keys: list[str]) -> None:
            raise ObjectStorageUnavailableError("S3 outage during purge")

        mem.on_delete = _boom
        failed_outcome = await elsewhere.run(
            resumed_plan, request="test-fail", trust=TrustErasure(configured=False)
        )
        assert failed_outcome.failed is True
        assert len(failed_outcome.skill_storage.failed) == 1
        assert failed_outcome.skill_storage.failed[0][0] == ws_a

        # 4) Best-effort helper for plain workspace deletion does not raise on error,
        #    and deletes once S3 recovers.
        assert await best_effort_delete_workspace_skill_objects(ws_a) == 0
        mem.on_delete = None
        assert await best_effort_delete_workspace_skill_objects(ws_a) == 1
        assert key_a2 not in mem.objects
        assert key_b1 in mem.objects
    finally:
        reset_skill_blob_store()
