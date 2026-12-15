"""Tests for organization export with S3-backed skill blobs (Step 4: Test 6 export part)."""

from __future__ import annotations

import base64
import json
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.organization_export import OrganizationExport
from switch_core.db.audit import ServerAuditAction
from switch_core.db.models import Organization, ServerAuditEvent, SkillBlob, Tenant
from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore
from switch_core.purge_organization import _print_receipt
from switch_core.skill_object_client import (
    InMemoryObjectClient,
    ObjectCorruptError,
    ObjectStorageUnavailableError,
    build_skill_object_key,
)
from switch_core.skill_storage import reset_skill_blob_store, set_skill_blob_store
from switch_core.tenant_context import tenant_scope


async def _seed_org_with_workspace(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, str]:
    org_id = str(uuid.uuid4())
    ws_id = str(uuid.uuid4())
    async with session_factory() as session:
        session.add(
            Organization(
                id=org_id,
                name="Export Org",
                slug=f"export-org-{org_id[:8]}",
            )
        )
        await session.flush()
        session.add(
            Tenant(
                id=ws_id,
                name="Export WS",
                slug=f"export-ws-{ws_id[:8]}",
                organization_id=org_id,
            )
        )
        await session.commit()
    return org_id, ws_id


async def test_organization_export_includes_s3_skill_blobs_and_handles_missing_and_unavailable(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fail_gets = False
    archived_key: str | None = None

    def _on_get(key: str) -> None:
        if fail_gets:
            raise ObjectStorageUnavailableError("S3 unavailable during export")
        if archived_key is not None and key == archived_key:
            raise ObjectCorruptError("InvalidObjectState (archived)")

    mem = InMemoryObjectClient(on_get=_on_get)
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="export-prefix",
        session_factory=session_factory,
    )
    set_skill_blob_store(store)
    try:
        org_id, ws_id = await _seed_org_with_workspace(session_factory)
        s3_bytes = b"# S3 Skill\nStored in object storage.\n"
        missing_bytes = b"# Missing Skill\nDeleted after snapshot.\n"
        corrupt_bytes = b"# Corrupt Skill\nTampered in storage.\n"
        db_bytes = b"# DB Skill\nStored inline.\n"

        with tenant_scope(ws_id):
            async with session_factory() as session:
                d_s3, _ = await store.put_blob(session, s3_bytes)
                d_missing, _ = await store.put_blob(session, missing_bytes)
                d_corrupt, _ = await store.put_blob(session, corrupt_bytes)
                # Also seed one db-backed row to verify mixed-mode export preserves base64 data.
                d_db = "d" * 64
                session.add(
                    SkillBlob(
                        tenant_id=ws_id,
                        content_sha256=d_db,
                        storage="db",
                        data=db_bytes,
                        size_bytes=len(db_bytes),
                    )
                )
                await session.commit()

        # Remove one object from S3, tamper with another, and simulate an archived object (ObjectCorruptError).
        missing_key = build_skill_object_key("export-prefix", ws_id, d_missing)
        mem.objects.pop(missing_key)
        corrupt_key = build_skill_object_key("export-prefix", ws_id, d_corrupt)
        mem.objects[corrupt_key] = (b"X" * len(corrupt_bytes), datetime.now(UTC))
        with tenant_scope(ws_id):
            async with session_factory() as session:
                d_archived, _ = await store.put_blob(session, b"# Archived\nGlacier.\n")
                await session.commit()
        archived_key = build_skill_object_key("export-prefix", ws_id, d_archived)

        exporter = OrganizationExport(
            session_factory=session_factory, engine=session_factory.kw["bind"]
        )
        archive_path = tmp_path / "org-export.zip"
        receipt = await exporter.run(
            org_id,
            archive_path,
            request="test-export-s3",
            include_default_workspace=False,
        )
        assert receipt.skill_blob_files == 1
        assert receipt.skill_blob_bytes == len(s3_bytes)
        assert receipt.missing_skill_blobs == 1
        assert receipt.corrupt_skill_blobs == 2

        _print_receipt(receipt)
        printed = capsys.readouterr().out
        assert "Skill blobs (S3): 1 file(s)" in printed
        assert "missing: 1, corrupt: 2" in printed
        assert "WARNING: this export is incomplete" in printed

        async with session_factory() as session:
            audit_event = (
                await session.scalars(
                    select(ServerAuditEvent).where(
                        ServerAuditEvent.action
                        == ServerAuditAction.ORGANIZATION_EXPORTED,
                        ServerAuditEvent.target_id == org_id,
                    )
                )
            ).one()
            assert audit_event.details is not None
            assert audit_event.details["skill_blob_files"] == 1
            assert audit_event.details["missing_skill_blobs"] == 1
            assert audit_event.details["corrupt_skill_blobs"] == 2

        with zipfile.ZipFile(archive_path, "r") as zf:
            expected_entry = f"skill_blobs/{ws_id}/{d_s3}"
            assert zf.read(expected_entry) == s3_bytes
            assert f"skill_blobs/{ws_id}/{d_corrupt}" not in zf.namelist()

            rows = [
                json.loads(line)
                for line in zf.read("tables/skill_blobs.jsonl").decode().splitlines()
                if line.strip()
            ]
            by_sha = {r["content_sha256"]: r for r in rows}
            assert by_sha[d_s3]["file"] == expected_entry
            assert by_sha[d_missing]["file"] is None
            assert by_sha[d_missing]["storage_missing"] is True
            assert by_sha[d_corrupt]["file"] is None
            assert by_sha[d_corrupt]["storage_corrupt"] is True
            assert base64.b64decode(by_sha[d_db]["data"]) == db_bytes
            assert "file" not in by_sha[d_db]

        # When S3 is unavailable, the export fails loudly and leaves no archive.
        fail_gets = True
        bad_path = tmp_path / "org-export-failed.zip"
        with pytest.raises(ObjectStorageUnavailableError):
            await exporter.run(
                org_id,
                bad_path,
                request="test-export-fail",
                include_default_workspace=False,
            )
        assert not bad_path.exists()
    finally:
        reset_skill_blob_store()


async def test_organization_export_preserves_skill_blob_row_order_across_batch_boundary(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """With more than 8 rows (mixed db and s3 across the 8-item S3 fetch batch
    boundary), skill_blobs.jsonl row order must match the database primary-key order."""
    mem = InMemoryObjectClient()
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="order-prefix",
        session_factory=session_factory,
    )
    set_skill_blob_store(store)
    try:
        org_id, ws_id = await _seed_org_with_workspace(session_factory)
        with tenant_scope(ws_id):
            async with session_factory() as session:
                # 10 S3 rows + 4 DB rows = 14 rows total (crosses the 8-row S3 batch boundary).
                for i in range(10):
                    await store.put_blob(session, f"s3-ordered-blob-{i}".encode())
                for i in range(4):
                    digest = f"{i:02x}" + "b" * 62
                    raw = f"db-ordered-blob-{i}".encode()
                    session.add(
                        SkillBlob(
                            tenant_id=ws_id,
                            content_sha256=digest,
                            storage="db",
                            data=raw,
                            size_bytes=len(raw),
                        )
                    )
                await session.commit()

                expected_order = list(
                    await session.scalars(
                        select(SkillBlob.content_sha256)
                        .where(SkillBlob.tenant_id == ws_id)
                        .order_by(SkillBlob.tenant_id, SkillBlob.content_sha256)
                    )
                )
        assert len(expected_order) == 14

        exporter = OrganizationExport(
            session_factory=session_factory, engine=session_factory.kw["bind"]
        )
        archive_path = tmp_path / "order-export.zip"
        receipt = await exporter.run(
            org_id,
            archive_path,
            request="test-export-order",
            include_default_workspace=False,
        )
        assert receipt.skill_blob_files == 10
        assert receipt.missing_skill_blobs == 0
        assert receipt.corrupt_skill_blobs == 0

        with zipfile.ZipFile(archive_path, "r") as zf:
            exported_order = [
                json.loads(line)["content_sha256"]
                for line in zf.read("tables/skill_blobs.jsonl").decode().splitlines()
                if line.strip()
            ]
        assert exported_order == expected_order
    finally:
        reset_skill_blob_store()
