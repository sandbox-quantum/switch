"""Tests for `switch-skill-storage` operator command (Step 5: Test 5 & Test 6 sweep part)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import ServerAuditAction
from switch_core.db.models import ServerAuditEvent, SkillBlob, require_tenant_id
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore
from switch_core.gateway.skills import (
    SkillCreateRequest,
    attach_skill_to_agent,
    create_skill,
    get_skill_store,
)
from switch_core.operator_commands import CommandRefused
from switch_core.skill_object_client import (
    InMemoryObjectClient,
    ObjectStorageUnavailableError,
    build_probe_key,
    build_skill_object_key,
)
from switch_core.skill_storage import reset_skill_blob_store, set_skill_blob_store
from switch_core.skill_storage_admin import (
    migrate_blobs,
    status_report,
    sweep_objects,
    verify_blobs,
)
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user

# ── Test 5: Migration, resumability, rollback, verify, audit ─────────────────


async def test_migrate_resumable_rollback_and_verify(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    put_calls = 0
    fail_on_call: int | None = None

    def _on_put(_key: str, _data: bytes) -> None:
        nonlocal put_calls
        put_calls += 1
        if fail_on_call is not None and put_calls == fail_on_call:
            raise ObjectStorageUnavailableError("injected mid-migration failure")

    mem = InMemoryObjectClient(on_put=_on_put)
    # Start in database write mode with S3 client attached (step 2 of 6.1).
    store = DefaultSkillBlobStore(
        write_mode="database",
        object_client=mem,
        key_prefix="mig",
        session_factory=session_factory,
    )
    set_skill_blob_store(store)
    try:
        tid = require_tenant_id()
        async with session_factory() as session:
            alice = await add_user(session, name="mig-alice")
            agent = await add_agent(session, name="mig-bot", owner_id=alice.id)
            await session.commit()

            s1 = await create_skill(
                SkillCreateRequest(
                    slug="skill-one",
                    description="First skill.",
                    content="# One\nBody one.\n",
                    files={"extra/a.txt": "alpha"},
                ),
                alice,
                session,
                get_skill_store(),
            )
            s2 = await create_skill(
                SkillCreateRequest(
                    slug="skill-two",
                    description="Second skill.",
                    content="# Two\nBody two.\n",
                ),
                alice,
                session,
                get_skill_store(),
            )
            await attach_skill_to_agent(
                agent.id, s1.id, alice, session, AgentStore(), get_skill_store()
            )
            await session.commit()

        # 3 blobs total in DB, 0 in S3.
        st0 = await status_report(session_factory, workspace_id=tid)
        assert st0[0].db_files == 3 and st0[0].s3_files == 0

        # Dry run changes nothing and writes no audit event.
        dry = await migrate_blobs(
            session_factory, mem, "mig", target="s3", workspace_id=tid, execute=False
        )
        assert dry.executed is False
        assert dry.moved == 3
        assert mem.objects == {}
        async with session_factory() as session:
            events = (
                await session.scalars(
                    select(ServerAuditEvent).where(
                        ServerAuditEvent.action
                        == ServerAuditAction.SKILL_STORAGE_MIGRATED
                    )
                )
            ).all()
            assert events == []

        # Inject a failure on the 2nd put (concurrency=1 so deterministic): 1st moves, 2nd fails.
        fail_on_call = 2
        with pytest.raises(ObjectStorageUnavailableError):
            await migrate_blobs(
                session_factory,
                mem,
                "mig",
                target="s3",
                workspace_id=tid,
                concurrency=1,
                execute=True,
            )
        st_mid = await status_report(session_factory, workspace_id=tid)
        assert st_mid[0].s3_files == 1 and st_mid[0].db_files == 2

        # Content is readable mid-migration (mixed db + s3 rows).
        async with session_factory() as session:
            b1 = await get_skill_store().get_bundle(session, s1.id)
            b2 = await get_skill_store().get_bundle(session, s2.id)
            assert b1 is not None and b2 is not None
            assert b1.files["extra/a.txt"] == "alpha"

        # Rerun without failure completes the remaining 2 blobs.
        fail_on_call = None
        done = await migrate_blobs(
            session_factory,
            mem,
            "mig",
            target="s3",
            workspace_id=tid,
            concurrency=4,
            execute=True,
        )
        assert done.moved == 2
        st_s3 = await status_report(session_factory, workspace_id=tid)
        assert st_s3[0].s3_files == 3 and st_s3[0].db_files == 0

        # A second rerun does nothing.
        noop = await migrate_blobs(
            session_factory, mem, "mig", target="s3", workspace_id=tid, execute=True
        )
        assert noop.moved == 0

        # Verify is clean (both shallow and deep).
        v_ok = await verify_blobs(
            session_factory, mem, "mig", deep=True, workspace_id=tid
        )
        assert v_ok.checked == 3 and v_ok.faults == []

        # Tamper with one object (same size, wrong hash) -> deep verify catches it.
        alpha_key = next(k for k, (v, _) in mem.objects.items() if v == b"alpha")
        mem.objects[alpha_key] = (b"omega", datetime.now(UTC))
        v_corrupt = await verify_blobs(
            session_factory, mem, "mig", deep=True, workspace_id=tid
        )
        assert len(v_corrupt.faults) == 1
        assert v_corrupt.faults[0].reason == "sha256_mismatch"
        assert v_corrupt.faults[0].skills == [
            {"skill_id": s1.id, "slug": "skill-one", "attached_agents": 1}
        ]

        # Delete the object -> shallow verify catches missing + names skill & agent count.
        mem.objects.pop(alpha_key)
        v_missing = await verify_blobs(
            session_factory, mem, "mig", deep=False, workspace_id=tid
        )
        assert len(v_missing.faults) == 1
        assert v_missing.faults[0].reason == "missing"
        assert v_missing.faults[0].skills[0]["attached_agents"] == 1

        # Restore object, then migrate --to database --execute restores DB bytes
        # and leaves S3 objects untouched.
        mem.objects[alpha_key] = (b"alpha", datetime.now(UTC))
        s3_keys_before = set(mem.objects)
        back = await migrate_blobs(
            session_factory,
            mem,
            "mig",
            target="database",
            workspace_id=tid,
            execute=True,
        )
        assert back.moved == 3
        st_back = await status_report(session_factory, workspace_id=tid)
        assert st_back[0].db_files == 3 and st_back[0].s3_files == 0
        assert set(mem.objects) == s3_keys_before  # Rollback never deletes from S3.

        # Audit events were recorded for executed runs.
        async with session_factory() as session:
            events = (
                await session.scalars(
                    select(ServerAuditEvent).where(
                        ServerAuditEvent.action
                        == ServerAuditAction.SKILL_STORAGE_MIGRATED
                    )
                )
            ).all()
            assert len(events) >= 2
    finally:
        reset_skill_blob_store()


# ── Test 6 (sweep part): Empty prefix guard, probes, orphans, unknown ws ────


async def test_sweep_guards_probes_orphans_and_unknown_workspaces(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mem = InMemoryObjectClient()
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="swp",
        session_factory=session_factory,
    )
    set_skill_blob_store(store)
    try:
        # 1) Empty prefix is refused unless --whole-bucket is passed.
        with pytest.raises(CommandRefused, match="--whole-bucket"):
            await sweep_objects(session_factory, mem, "", execute=False)

        tid = require_tenant_id()
        now = datetime.now(UTC)

        # Seed one live s3 row and one db row (whose S3 object is a leftover).
        async with session_factory() as session:
            d_live, _ = await store.put_blob(session, b"live-s3-object")
            d_db = "d" * 64
            session.add(
                SkillBlob(
                    tenant_id=tid,
                    content_sha256=d_db,
                    storage="db",
                    data=b"inline-db-bytes",
                    size_bytes=15,
                )
            )
            await session.commit()

        live_key = build_skill_object_key("swp", tid, d_live)
        db_leftover_key = build_skill_object_key("swp", tid, d_db)
        orphan_key = build_skill_object_key("swp", tid, "e" * 64)
        gone_ws_id = str(uuid.uuid4())
        gone_ws_key = build_skill_object_key("swp", gone_ws_id, "f" * 64)
        old_probe_key = build_probe_key("swp", "oldprobe")
        fresh_probe_key = build_probe_key("swp", "freshprobe")
        unrecognized_key = "swp/not-a-uuid/readme.txt"

        mem.objects[db_leftover_key] = (b"inline-db-bytes", now)
        mem.objects[orphan_key] = (b"orphan-bytes", now)
        mem.objects[gone_ws_key] = (b"gone-ws-bytes", now)
        mem.objects[old_probe_key] = (b"probe", now - timedelta(hours=2))
        mem.objects[fresh_probe_key] = (b"probe", now - timedelta(minutes=10))
        mem.objects[unrecognized_key] = (b"keep-me", now)

        # Dry run reports what would be deleted and removes nothing.
        dry = await sweep_objects(
            session_factory, mem, "swp", bucket="b", execute=False, now=now
        )
        assert dry.deleted_orphans == [orphan_key]
        assert dry.deleted_db_leftovers == [db_leftover_key]
        assert dry.deleted_unknown_workspace_objects == [gone_ws_key]
        assert dry.deleted_stale_probes == [old_probe_key]
        assert dry.kept_fresh_probes == [fresh_probe_key]
        assert dry.unrecognized_keys == [unrecognized_key]
        assert {
            live_key,
            db_leftover_key,
            orphan_key,
            gone_ws_key,
            old_probe_key,
            fresh_probe_key,
            unrecognized_key,
        } <= set(mem.objects)

        # Execute deletes only orphans, db leftovers, gone workspace objects, and old probes.
        executed = await sweep_objects(
            session_factory, mem, "swp", bucket="b", execute=True, now=now
        )
        assert executed.executed is True
        assert live_key in mem.objects
        assert fresh_probe_key in mem.objects
        assert unrecognized_key in mem.objects
        assert db_leftover_key not in mem.objects
        assert orphan_key not in mem.objects
        assert gone_ws_key not in mem.objects
        assert old_probe_key not in mem.objects

        # Audit event recorded for executed sweep.
        async with session_factory() as session:
            events = (
                await session.scalars(
                    select(ServerAuditEvent).where(
                        ServerAuditEvent.action == ServerAuditAction.SKILL_STORAGE_SWEPT
                    )
                )
            ).all()
            assert len(events) == 1
    finally:
        reset_skill_blob_store()
