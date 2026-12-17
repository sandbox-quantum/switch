"""Tests for `switch-skill-storage` operator command (Step 5: Test 5 & Test 6 sweep part)."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.config import SwitchConfig
from switch_core.db.audit import ServerAuditAction
from switch_core.db.models import ServerAuditEvent, SkillBlob, Tenant, require_tenant_id
from switch_core.db.session_scope import tenant_session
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
    ObjectCorruptError,
    ObjectInfo,
    ObjectStorageUnavailableError,
    build_probe_key,
    build_skill_object_key,
)
from switch_core.skill_storage import reset_skill_blob_store, set_skill_blob_store
from switch_core.skill_storage_admin import (
    _parser,
    _run_command,
    migrate_blobs,
    status_report,
    sweep_objects,
    verify_blobs,
)
from switch_core.skill_storage_admin import (
    main as cli_main,
)
from switch_core.tenant_context import no_tenant, tenant_scope
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.gateway.test_skills_sharing_races import _waiting_for_a_lock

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
        assert dry.would_move == 3
        assert dry.moved == 0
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

        # Even a failed --execute run records an audit event with the error and
        # partial progress.
        async with session_factory() as session:
            mid_events = (
                await session.scalars(
                    select(ServerAuditEvent).where(
                        ServerAuditEvent.action
                        == ServerAuditAction.SKILL_STORAGE_MIGRATED
                    )
                )
            ).all()
            assert len(mid_events) == 1
            assert mid_events[0].details is not None
            assert mid_events[0].details["moved"] == 1
            assert "injected mid-migration failure" in mid_events[0].details["error"]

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

        # ObjectCorruptError (e.g. archived/KMS error) on deep verify is reported
        # as a fault rather than crashing the command.
        class _CorruptAlphaClient(InMemoryObjectClient):
            async def get(
                self,
                key: str,
                *,
                max_bytes: int | None = None,
                deadline: float | None = None,
            ) -> bytes:
                if key == alpha_key:
                    raise ObjectCorruptError("InvalidObjectState: archived")
                return await super().get(key, max_bytes=max_bytes, deadline=deadline)

        corrupt_client = _CorruptAlphaClient()
        corrupt_client.objects = dict(mem.objects)
        v_obj_corrupt = await verify_blobs(
            session_factory, corrupt_client, "mig", deep=True, workspace_id=tid
        )
        assert len(v_obj_corrupt.faults) == 1
        assert v_obj_corrupt.faults[0].reason.startswith("corrupt (")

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


async def test_sweep_keeps_uncommitted_save_in_newly_created_workspace(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Guard A: a workspace created after sweep's tenant snapshot with an uncommitted
    save must serialize on the placeholder and keep its object when the save commits."""
    new_tid = str(uuid.uuid4())
    payload = b"brand-new-workspace-skill"
    digest = hashlib.sha256(payload).hexdigest()
    new_key = build_skill_object_key("swp", new_tid, digest)
    uncommitted_session: AsyncSession | None = None

    class _RaceListClient(InMemoryObjectClient):
        async def list(
            self, prefix: str, *, deadline: float | None = None
        ) -> list[ObjectInfo]:
            nonlocal uncommitted_session
            # Create and commit the new Tenant AFTER sweep computed `known`.
            with no_tenant():
                async with session_factory() as setup_s:
                    setup_s.add(
                        Tenant(
                            id=new_tid,
                            slug=f"new-{new_tid[:8]}",
                            name="New Workspace",
                        )
                    )
                    await setup_s.commit()
            # Upload object and hold an uncommitted SkillBlob INSERT.
            self.objects[new_key] = (payload, datetime.now(UTC))
            uncommitted_session = session_factory()
            await uncommitted_session.__aenter__()
            await uncommitted_session.execute(
                text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                {"tid": new_tid},
            )
            uncommitted_session.add(
                SkillBlob(
                    tenant_id=new_tid,
                    content_sha256=digest,
                    storage="s3",
                    data=None,
                    size_bytes=len(payload),
                )
            )
            await uncommitted_session.flush()
            return await super().list(prefix, deadline=deadline)

    client = _RaceListClient()
    sweep_task = asyncio.create_task(
        sweep_objects(session_factory, client, "swp", bucket="b", execute=True)
    )
    try:
        # Wait deterministically until sweep's placeholder INSERT blocks on
        # uncommitted_session's PK lock.
        await _waiting_for_a_lock(session_factory, sessions=1)
        assert not sweep_task.done()
        assert uncommitted_session is not None
        await uncommitted_session.commit()
        report = await sweep_task
        assert new_key in client.objects
        assert report.deleted_orphans == []
        assert report.deleted_unknown_workspace_objects == []
    finally:
        if not sweep_task.done():
            sweep_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sweep_task
        if uncommitted_session is not None:
            await uncommitted_session.__aexit__(None, None, None)


async def test_sweep_keeps_live_workspace_uncommitted_save(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Guard B: an uncommitted save in a known workspace blocks sweep's placeholder
    and keeps its object once committed."""
    tid = require_tenant_id()
    payload = b"known-workspace-in-flight-skill"
    digest = hashlib.sha256(payload).hexdigest()
    key = build_skill_object_key("swp", tid, digest)

    client = InMemoryObjectClient()
    client.objects[key] = (payload, datetime.now(UTC))

    async with tenant_session(session_factory, tid) as save_session:
        save_session.add(
            SkillBlob(
                tenant_id=tid,
                content_sha256=digest,
                storage="s3",
                data=None,
                size_bytes=len(payload),
            )
        )
        await save_session.flush()

        sweep_task = asyncio.create_task(
            sweep_objects(session_factory, client, "swp", bucket="b", execute=True)
        )
        try:
            await _waiting_for_a_lock(session_factory, sessions=1)
            assert not sweep_task.done()
            await save_session.commit()
            report = await sweep_task
            assert key in client.objects
            assert report.deleted_orphans == []
        finally:
            if not sweep_task.done():
                sweep_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await sweep_task


async def test_sweep_keeps_object_when_db_row_flips_to_s3_before_for_update(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Guard C: when migrate --to s3 flips a db row to s3 while sweep is checking
    it, sweep's FOR UPDATE lock waits, re-reads storage='s3', and keeps the object."""
    tid = require_tenant_id()
    payload = b"migrating-db-to-s3-blob"
    digest = hashlib.sha256(payload).hexdigest()
    key = build_skill_object_key("swp", tid, digest)

    async with tenant_session(session_factory, tid) as setup_s:
        setup_s.add(
            SkillBlob(
                tenant_id=tid,
                content_sha256=digest,
                storage="db",
                data=payload,
                size_bytes=len(payload),
            )
        )
        await setup_s.commit()

    client = InMemoryObjectClient()
    client.objects[key] = (payload, datetime.now(UTC))

    # Open a concurrent migrate transaction that flips storage='db' -> 's3'
    # without committing yet. Sweep's plain SELECT sees committed 'db', then
    # its FOR UPDATE blocks until mig_session commits.
    async with tenant_session(session_factory, tid) as mig_session:
        await mig_session.execute(
            update(SkillBlob)
            .where(
                SkillBlob.tenant_id == tid,
                SkillBlob.content_sha256 == digest,
            )
            .values(storage="s3", data=None)
        )
        await mig_session.flush()

        sweep_task = asyncio.create_task(
            sweep_objects(session_factory, client, "swp", bucket="b", execute=True)
        )
        try:
            await _waiting_for_a_lock(session_factory, sessions=1)
            assert not sweep_task.done()
            await mig_session.commit()
            report = await sweep_task
            assert key in client.objects
            assert report.deleted_db_leftovers == []
        finally:
            if not sweep_task.done():
                sweep_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await sweep_task


async def test_non_fk_integrity_error_not_treated_as_deleted_workspace(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Only SQLSTATE 23503 (foreign_key_violation) counts as a deleted workspace;
    any other IntegrityError (even if its text mentions 'tenants') must not be
    swallowed or trigger object deletion."""

    class _FakeCheckViolation(Exception):
        sqlstate = "23514"

    fake_err = IntegrityError(
        "INSERT INTO skill_blobs ...",
        {},
        _FakeCheckViolation("check constraint referencing tenants failed"),
    )

    tid = require_tenant_id()
    digest = "a" * 64
    key = build_skill_object_key("swp", tid, digest)
    mem = InMemoryObjectClient()
    mem.objects[key] = (b"keep-on-non-fk-error", datetime.now(UTC))

    # Wrap session_factory so the placeholder INSERT raises the non-23503 IntegrityError.
    class _FailingPlaceholderSession:
        def __init__(self, inner: AsyncSession) -> None:
            self._inner = inner

        async def __aenter__(self) -> _FailingPlaceholderSession:
            await self._inner.__aenter__()
            return self

        async def __aexit__(self, *args: object) -> None:
            await self._inner.__aexit__(*args)

        async def execute(
            self, stmt: object, *args: object, **kwargs: object
        ) -> object:
            sql = str(stmt)
            if "INSERT INTO skill_blobs" in sql:
                raise fake_err
            return await self._inner.execute(stmt, *args, **kwargs)  # type: ignore[call-overload]

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

    def _wrapped_factory() -> _FailingPlaceholderSession:
        return _FailingPlaceholderSession(session_factory())

    # 1) Sweep must re-raise the non-23503 IntegrityError and keep the S3 object.
    with pytest.raises(IntegrityError):
        await sweep_objects(
            _wrapped_factory,  # type: ignore[arg-type]
            mem,
            "swp",
            bucket="b",
            execute=True,
        )
    assert key in mem.objects

    # 2) Delete worker must treat the non-23503 IntegrityError as a delete failure
    #    (not silently drop it as a deleted workspace) and keep the S3 object.
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="swp",
        session_factory=_wrapped_factory,  # type: ignore[arg-type]
    )
    await store._delete_s3_object_with_placeholder(tid, digest)
    assert store.delete_failures == 1
    assert key in mem.objects


def test_cli_main_check_without_bucket_prints_clean_refusal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Running `switch-skill-storage check` with no bucket prints a clean
    `Refused:` line and exits non-zero without a traceback."""
    cfg = SwitchConfig(
        db_host="127.0.0.1",
        db_port="5432",
        db_user="switch_app",
        db_password="pw",
        db_name="switch",
        id_server_name="switch.local",
        agent_registration_token="token",
        secret_keys="k1:" + "x" * 40,
        controller_token_secret="c" * 40,
        gateway_admin_email="admin@example.com",
        gateway_admin_password="pw",
        skill_storage="database",
        skill_s3_bucket="",
    )
    monkeypatch.setattr(sys, "argv", ["switch-skill-storage", "check"])
    monkeypatch.setattr("switch_core.operator_commands.SwitchConfig", lambda: cfg)

    with pytest.raises(SystemExit) as exc_info:
        cli_main()
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "Refused:" in err
    assert "SKILL_S3_BUCKET is not configured" in err
    assert "Traceback" not in err


async def test_migrate_to_database_skips_missing_and_corrupt_and_exits_nonzero(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`migrate --to database --execute` skips missing and corrupt objects,
    reports them with workspace/digest/skills, moves everything else across
    later workspaces, and exits non-zero."""
    mem = InMemoryObjectClient()
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="rb",
        session_factory=session_factory,
    )
    set_skill_blob_store(store)
    try:
        ws1 = require_tenant_id()
        ws2 = str(uuid.uuid4())
        with no_tenant():
            async with session_factory() as s:
                s.add(Tenant(id=ws2, slug=f"rb-ws2-{ws2[:8]}", name="Rollback WS2"))
                await s.commit()

        # Seed ws1 with 3 S3 skills: healthy, missing, corrupt.
        with tenant_scope(ws1):
            async with session_factory() as session:
                alice = await add_user(session, name="rb-alice")
                await session.commit()
                await create_skill(
                    SkillCreateRequest(
                        slug="rb-healthy",
                        description="Healthy.",
                        content="# Healthy\nStays intact.\n",
                    ),
                    alice,
                    session,
                    get_skill_store(),
                )
                s_missing = await create_skill(
                    SkillCreateRequest(
                        slug="rb-missing",
                        description="Missing.",
                        content="# Missing\nDeleted from S3.\n",
                    ),
                    alice,
                    session,
                    get_skill_store(),
                )
                s_corrupt = await create_skill(
                    SkillCreateRequest(
                        slug="rb-corrupt",
                        description="Corrupt.",
                        content="# Corrupt\nTampered in S3.\n",
                    ),
                    alice,
                    session,
                    get_skill_store(),
                )
                await session.commit()

        # Seed ws2 with 1 healthy S3 blob so we prove later workspaces still migrate.
        with tenant_scope(ws2):
            async with session_factory() as session:
                d_ws2, _ = await store.put_blob(session, b"# WS2\nHealthy in ws2.\n")
                await session.commit()

        missing_key = next(
            k for k, (v, _) in mem.objects.items() if b"Deleted from S3." in v
        )
        corrupt_key = next(
            k for k, (v, _) in mem.objects.items() if b"Tampered in S3." in v
        )
        corrupt_len = len(mem.objects[corrupt_key][0])
        mem.objects.pop(missing_key)
        mem.objects[corrupt_key] = (b"Z" * corrupt_len, datetime.now(UTC))

        # Run through _run_command with database() yielding our test session_factory.
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _fake_db(_cfg: Any, *, restricted: bool) -> Any:
            assert restricted is True
            yield session_factory

        monkeypatch.setattr("switch_core.skill_storage_admin.database", _fake_db)
        cfg = SwitchConfig(
            db_host="127.0.0.1",
            db_port="5432",
            db_user="switch_app",
            db_password="pw",
            db_name="switch",
            id_server_name="switch.local",
            agent_registration_token="token",
            secret_keys="k1:" + "x" * 40,
            controller_token_secret="c" * 40,
            gateway_admin_email="admin@example.com",
            gateway_admin_password="pw",
            skill_storage="database",
            skill_s3_bucket="rb-bucket",
            skill_s3_prefix="rb",
        )
        args = argparse.Namespace(
            subcommand="migrate",
            target="database",
            workspace=None,
            concurrency=2,
            execute=True,
        )
        rc = await _run_command(cfg, args)
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        assert out["moved"] == 2  # ws1 healthy + ws2 healthy
        assert len(out["faults"]) == 2
        by_reason = {f["reason"]: f for f in out["faults"]}
        assert "missing" in by_reason
        assert "sha256_mismatch" in by_reason
        assert by_reason["missing"]["skills"][0]["skill_id"] == s_missing.id
        assert by_reason["sha256_mismatch"]["skills"][0]["skill_id"] == s_corrupt.id

        # Confirm ws2's blob moved to db and ws1's two broken rows stayed s3.
        with tenant_scope(ws2):
            async with session_factory() as session:
                row = await session.get(SkillBlob, (ws2, d_ws2))
                assert row is not None and row.storage == "db"
    finally:
        reset_skill_blob_store()


async def test_delete_worker_migrate_and_sweep_disable_idle_in_transaction_timeout(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The delete worker, `migrate_blobs`, and `sweep_objects` each execute
    `SET LOCAL idle_in_transaction_session_timeout = 0` as the first statement
    of their per-blob transaction (before any lock or S3 call)."""
    sync_engine = session_factory.kw["bind"].sync_engine
    recorded: list[str] = []

    def _on_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        recorded.append(statement)

    def _non_config(stmts: list[str]) -> list[str]:
        return [s for s in stmts if "set_config" not in s]

    tid = require_tenant_id()
    mem = InMemoryObjectClient()
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="idle",
        session_factory=session_factory,
    )

    # Seed one DB blob for migrate and one orphan S3 object for sweep + delete worker.
    db_payload = b"migrate-idle-timeout-check"
    db_digest = hashlib.sha256(db_payload).hexdigest()
    orphan_digest = "c" * 64
    orphan_key = build_skill_object_key("idle", tid, orphan_digest)
    with tenant_scope(tid):
        async with session_factory() as session:
            session.add(
                SkillBlob(
                    tenant_id=tid,
                    content_sha256=db_digest,
                    storage="db",
                    data=db_payload,
                    size_bytes=len(db_payload),
                )
            )
            await session.commit()

    event.listen(sync_engine, "before_cursor_execute", _on_execute)
    try:
        # 1) Delete worker placeholder transaction: SET LOCAL immediately before INSERT.
        mem.objects[orphan_key] = (b"orphan", datetime.now(UTC))
        recorded.clear()
        await store._delete_s3_object_with_placeholder(tid, orphan_digest)
        del_stmts = _non_config(recorded)
        ins_idx = next(
            i for i, s in enumerate(del_stmts) if "INSERT INTO skill_blobs" in s
        )
        assert ins_idx > 0
        assert (
            "SET LOCAL idle_in_transaction_session_timeout = 0"
            in del_stmts[ins_idx - 1]
        )

        # 2) migrate_blobs per-blob transaction: SET LOCAL immediately before FOR NO KEY UPDATE.
        recorded.clear()
        await migrate_blobs(
            session_factory,
            mem,
            "idle",
            target="s3",
            workspace_id=tid,
            concurrency=1,
            execute=True,
        )
        mig_stmts = _non_config(recorded)
        lock_idx = next(i for i, s in enumerate(mig_stmts) if "FOR NO KEY UPDATE" in s)
        assert lock_idx > 0
        assert (
            "SET LOCAL idle_in_transaction_session_timeout = 0"
            in mig_stmts[lock_idx - 1]
        )

        # 3) sweep_objects per-key transaction: SET LOCAL immediately before SELECT skill_blobs.storage.
        mem.objects[orphan_key] = (b"orphan-again", datetime.now(UTC))
        recorded.clear()
        await sweep_objects(session_factory, mem, "idle", bucket="b", execute=True)
        swp_stmts = _non_config(recorded)
        sel_idx = next(
            i for i, s in enumerate(swp_stmts) if "SELECT skill_blobs.storage" in s
        )
        assert sel_idx > 0
        assert (
            "SET LOCAL idle_in_transaction_session_timeout = 0"
            in swp_stmts[sel_idx - 1]
        )
    finally:
        event.remove(sync_engine, "before_cursor_execute", _on_execute)


async def test_sweep_records_failed_deletes_and_exits_nonzero(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When `delete_many` returns failed keys across any of sweep's 4 delete
    paths, those keys are counted in `failed_deletes` (not `deleted_*`), recorded
    in the audit event, and the CLI exits non-zero."""
    tid = require_tenant_id()
    gone_tid = str(uuid.uuid4())
    db_payload = b"# DB leftover\n"
    db_digest = hashlib.sha256(db_payload).hexdigest()
    orphan_digest = hashlib.sha256(b"orphan").hexdigest()
    gone_digest = hashlib.sha256(b"gone").hexdigest()

    with tenant_scope(tid):
        async with session_factory() as session:
            session.add(
                SkillBlob(
                    tenant_id=tid,
                    content_sha256=db_digest,
                    storage="db",
                    data=db_payload,
                    size_bytes=len(db_payload),
                )
            )
            await session.commit()

    class _FailingDeleteClient(InMemoryObjectClient):
        async def delete_many(
            self, keys: Any, *, deadline: float | None = None
        ) -> list[str]:
            del deadline
            return list(keys)

    client = _FailingDeleteClient()
    old_ts = datetime.now(UTC) - timedelta(hours=2)
    stale_probe = "sf/.probe/stale-token"
    orphan_key = build_skill_object_key("sf", tid, orphan_digest)
    db_leftover_key = build_skill_object_key("sf", tid, db_digest)
    gone_key = build_skill_object_key("sf", gone_tid, gone_digest)
    client.objects[stale_probe] = (b"probe", old_ts)
    client.objects[orphan_key] = (b"orphan", old_ts)
    client.objects[db_leftover_key] = (db_payload, old_ts)
    client.objects[gone_key] = (b"gone", old_ts)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _fake_db(_cfg: Any, *, restricted: bool) -> Any:
        assert restricted is True
        yield session_factory

    monkeypatch.setattr("switch_core.skill_storage_admin.database", _fake_db)
    set_skill_blob_store(
        DefaultSkillBlobStore(
            write_mode="s3",
            object_client=client,
            key_prefix="sf",
            cache_max_bytes=0,
        )
    )
    try:
        cfg = SwitchConfig(
            db_host="127.0.0.1",
            db_port="5432",
            db_user="switch_app",
            db_password="pw",
            db_name="switch",
            id_server_name="switch.local",
            agent_registration_token="token",
            secret_keys="k1:" + "x" * 40,
            controller_token_secret="c" * 40,
            gateway_admin_email="admin@example.com",
            gateway_admin_password="pw",
            skill_storage="s3",
            skill_s3_bucket="sweep-fail-bucket",
            skill_s3_prefix="sf",
        )
        args = _parser().parse_args(["sweep", "--execute"])
        rc = await _run_command(cfg, args)
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        assert out["deleted_stale_probes"] == 0
        assert out["deleted_orphans"] == 0
        assert out["deleted_db_leftovers"] == 0
        assert out["deleted_unknown_workspace_objects"] == 0
        assert sorted(out["failed_deletes"]) == sorted(
            [stale_probe, orphan_key, db_leftover_key, gone_key]
        )

        with no_tenant():
            async with session_factory() as session:
                ev = (
                    (
                        await session.execute(
                            select(ServerAuditEvent).where(
                                ServerAuditEvent.action
                                == ServerAuditAction.SKILL_STORAGE_SWEPT,
                                ServerAuditEvent.target_id == "sf",
                            )
                        )
                    )
                    .scalars()
                    .one()
                )
                assert ev is not None
                assert ev.details["deleted_stale_probes"] == 0
                assert ev.details["deleted_orphans"] == 0
                assert ev.details["deleted_db_leftovers"] == 0
                assert ev.details["deleted_unknown_workspace_objects"] == 0
                assert ev.details["failed_deletes"] == 4
    finally:
        reset_skill_blob_store()
