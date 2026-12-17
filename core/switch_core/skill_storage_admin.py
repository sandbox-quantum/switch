"""`switch-skill-storage`: operator command for optional S3 skill blob storage.

Subcommands:
- `check`: validate settings and run the S3 probe (put/get/list/delete).
- `status`: per-workspace and total counts/bytes in database vs S3 (read-only).
- `migrate --to s3|database [--workspace ID] [--concurrency N] [--execute]`:
  idempotent, resumable migration with dry-run default.
- `verify [--deep] [--workspace ID]`: verify every `s3` row has its object
  with matching size (and SHA-256 with `--deep`), naming affected skills and
  attached agent counts on any fault.
- `sweep [--execute] [--whole-bucket]`: remove orphaned objects and stale
  probe objects (>1h old), safely locked against concurrent saves/migrations.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.config import SwitchConfig
from switch_core.db.audit import (
    PLATFORM_OPERATOR_COMMAND,
    ServerAuditAction,
    record_server_audit_event,
)
from switch_core.db.models import (
    Skill,
    SkillBlob,
    SkillFile,
    agent_user_skills,
)
from switch_core.db.runtime_role import RuntimeRoleError
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.operator_commands import (
    CommandRefused,
    database,
    print_refusal,
    run,
)
from switch_core.skill_object_client import (
    ObjectClient,
    ObjectCorruptError,
    ObjectNotFoundError,
    ObjectStorageError,
    build_skill_object_key,
    build_tenant_prefix,
    normalize_skill_s3_prefix,
    probe_object_client,
)
from switch_core.skill_storage import (
    configure_skill_storage,
    get_skill_blob_store,
    reset_skill_blob_store,
)
from switch_core.tenant_context import no_tenant

COMMAND = "switch-skill-storage"
_FOREIGN_KEY_VIOLATION = "23503"
_PROBE_MAX_AGE = timedelta(hours=1)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_CONCURRENCY = 16


@dataclass
class WorkspaceStatus:
    tenant_id: str
    db_files: int = 0
    db_bytes: int = 0
    s3_files: int = 0
    s3_bytes: int = 0


@dataclass
class MigrateReport:
    target: Literal["s3", "database"]
    executed: bool
    by_workspace: dict[str, int] = field(default_factory=dict)
    moved: int = 0
    would_move: int = 0
    skipped: int = 0
    faults: list[VerifyFault] = field(default_factory=list)


@dataclass
class VerifyFault:
    tenant_id: str
    content_sha256: str
    reason: str
    skills: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class VerifyReport:
    checked: int = 0
    faults: list[VerifyFault] = field(default_factory=list)


@dataclass
class SweepReport:
    bucket: str
    prefix: str
    known_workspaces: int
    executed: bool
    deleted_orphans: list[str] = field(default_factory=list)
    deleted_db_leftovers: list[str] = field(default_factory=list)
    deleted_unknown_workspace_objects: list[str] = field(default_factory=list)
    deleted_stale_probes: list[str] = field(default_factory=list)
    failed_deletes: list[str] = field(default_factory=list)
    kept_fresh_probes: list[str] = field(default_factory=list)
    unrecognized_keys: list[str] = field(default_factory=list)


def _require_object_client() -> tuple[ObjectClient, str]:
    store = get_skill_blob_store()
    if not isinstance(store, DefaultSkillBlobStore) or store.object_client is None:
        raise CommandRefused(
            "SKILL_S3_BUCKET is not configured; no S3 object client is available."
        )
    return store.object_client, store.key_prefix


async def _target_tenants(
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: str | None,
) -> list[str]:
    if workspace_id is not None:
        return [workspace_id]
    return sorted(await all_tenant_ids(session_factory))


async def status_report(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    workspace_id: str | None = None,
) -> list[WorkspaceStatus]:
    tenants = await _target_tenants(session_factory, workspace_id)
    out: list[WorkspaceStatus] = []
    for tid in tenants:
        ws = WorkspaceStatus(tenant_id=tid)
        async with tenant_session(session_factory, tid) as session:
            rows = (
                await session.execute(
                    select(
                        SkillBlob.storage,
                        func.count(),
                        func.coalesce(func.sum(SkillBlob.size_bytes), 0),
                    )
                    .where(SkillBlob.tenant_id == tid)
                    .group_by(SkillBlob.storage)
                )
            ).all()
        for storage, count, total_bytes in rows:
            if storage == "db":
                ws.db_files = int(count)
                ws.db_bytes = int(total_bytes)
            elif storage == "s3":
                ws.s3_files = int(count)
                ws.s3_bytes = int(total_bytes)
        out.append(ws)
    return out


async def migrate_blobs(
    session_factory: async_sessionmaker[AsyncSession],
    client: ObjectClient,
    key_prefix: str,
    *,
    target: Literal["s3", "database"],
    workspace_id: str | None = None,
    concurrency: int = 4,
    execute: bool = False,
) -> MigrateReport:
    if concurrency < 1 or concurrency > _MAX_CONCURRENCY:
        raise CommandRefused(
            f"--concurrency must be between 1 and {_MAX_CONCURRENCY}, got {concurrency}."
        )
    source_storage = "db" if target == "s3" else "s3"
    target_storage = "s3" if target == "s3" else "db"
    tenants = await _target_tenants(session_factory, workspace_id)
    report = MigrateReport(target=target, executed=execute)

    sem = asyncio.Semaphore(concurrency)
    stop_flag = False

    async def _migrate_one(tid: str, digest: str) -> bool | VerifyFault:
        nonlocal stop_flag
        async with sem:
            if stop_flag:
                return False
            try:
                async with tenant_session(session_factory, tid) as session:
                    await session.execute(
                        text("SET LOCAL idle_in_transaction_session_timeout = 0")
                    )
                    row = (
                        await session.execute(
                            select(SkillBlob)
                            .where(
                                SkillBlob.tenant_id == tid,
                                SkillBlob.content_sha256 == digest,
                            )
                            # SQLAlchemy compiles `key_share=True` (without `read=True`)
                            # to PostgreSQL `FOR NO KEY UPDATE`.
                            .with_for_update(key_share=True)
                        )
                    ).scalar_one_or_none()
                    if row is None or row.storage == target_storage:
                        return False

                    key = build_skill_object_key(key_prefix, tid, digest)
                    if target == "s3":
                        if row.data is None:
                            raise RuntimeError(
                                f"Cannot migrate db row {tid}/{digest} with NULL data."
                            )
                        raw = bytes(row.data)
                        await client.put(key, raw, sha256_hex=digest, deadline=None)
                        fetched = await client.get(
                            key, max_bytes=len(raw) + 1, deadline=None
                        )
                        if (
                            len(fetched) != len(raw)
                            or hashlib.sha256(fetched).hexdigest() != digest
                        ):
                            raise RuntimeError(
                                f"Read-back verification failed for {tid}/{digest}."
                            )
                        row.storage = "s3"
                        row.data = None
                        await session.commit()
                        return True

                    # target == "database": get from S3, verify hash, write back to DB;
                    # never delete from S3 on rollback. Missing or corrupt objects are
                    # skipped and reported so later blobs and workspaces still migrate;
                    # unavailable storage stops the run.
                    fault_reason: str | None = None
                    try:
                        fetched = await client.get(
                            key, max_bytes=int(row.size_bytes) + 1, deadline=None
                        )
                    except ObjectNotFoundError:
                        fault_reason = "missing"
                    except ObjectCorruptError as exc:
                        fault_reason = f"corrupt ({exc})"
                    else:
                        if len(fetched) != int(row.size_bytes):
                            fault_reason = (
                                f"size_mismatch (expected={row.size_bytes}, "
                                f"got={len(fetched)})"
                            )
                        elif hashlib.sha256(fetched).hexdigest() != digest:
                            fault_reason = "sha256_mismatch"

                    if fault_reason is not None:
                        skills = await _affected_skills_for_blob(session, tid, digest)
                        await session.rollback()
                        return VerifyFault(
                            tenant_id=tid,
                            content_sha256=digest,
                            reason=fault_reason,
                            skills=skills,
                        )

                    row.storage = "db"
                    row.data = fetched
                    await session.commit()
                    return True
            except BaseException:
                stop_flag = True
                raise

    error_msg: str | None = None
    try:
        for tid in tenants:
            async with tenant_session(session_factory, tid) as session:
                digests = list(
                    (
                        await session.scalars(
                            select(SkillBlob.content_sha256)
                            .where(
                                SkillBlob.tenant_id == tid,
                                SkillBlob.storage == source_storage,
                            )
                            .order_by(SkillBlob.content_sha256.asc())
                        )
                    ).all()
                )
            if not execute:
                if digests:
                    report.by_workspace[tid] = len(digests)
                    report.would_move += len(digests)
                continue

            if not digests:
                continue
            results = await asyncio.gather(
                *(_migrate_one(tid, d) for d in digests),
                return_exceptions=True,
            )
            moved_here = sum(1 for r in results if r is True)
            skipped_here = sum(1 for r in results if r is False)
            faults_here = [r for r in results if isinstance(r, VerifyFault)]
            if moved_here:
                report.by_workspace[tid] = moved_here
            report.moved += moved_here
            report.skipped += skipped_here
            report.faults.extend(faults_here)
            first_error = next(
                (r for r in results if isinstance(r, BaseException)), None
            )
            if first_error is not None:
                raise first_error
    except BaseException as exc:
        error_msg = str(exc)
        raise
    finally:
        if execute:
            with no_tenant():
                async with session_factory() as session:
                    await record_server_audit_event(
                        session,
                        actor_user_id=None,
                        action=ServerAuditAction.SKILL_STORAGE_MIGRATED,
                        target_type="skill_storage",
                        target_id=target,
                        details={
                            "target": target,
                            "workspace": workspace_id,
                            "moved": report.moved,
                            "skipped": report.skipped,
                            "faults": len(report.faults),
                            "by_workspace": report.by_workspace,
                            **({"error": error_msg} if error_msg is not None else {}),
                            PLATFORM_OPERATOR_COMMAND: True,
                        },
                    )
                    await session.commit()
    return report


async def _affected_skills_for_blob(
    session: AsyncSession, tenant_id: str, digest: str
) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(
                Skill.id,
                Skill.slug,
                func.count(agent_user_skills.c.agent_id),
            )
            .join(
                SkillFile,
                (SkillFile.skill_id == Skill.id)
                & (SkillFile.tenant_id == Skill.tenant_id),
            )
            .outerjoin(
                agent_user_skills,
                (agent_user_skills.c.skill_id == Skill.id)
                & (agent_user_skills.c.tenant_id == Skill.tenant_id),
            )
            .where(
                Skill.tenant_id == tenant_id,
                SkillFile.tenant_id == tenant_id,
                SkillFile.content_sha256 == digest,
            )
            .group_by(Skill.id, Skill.slug)
            .order_by(Skill.slug.asc())
        )
    ).all()
    return [
        {"skill_id": str(sid), "slug": str(slug), "attached_agents": int(agent_count)}
        for sid, slug, agent_count in rows
    ]


async def verify_blobs(
    session_factory: async_sessionmaker[AsyncSession],
    client: ObjectClient,
    key_prefix: str,
    *,
    deep: bool = False,
    workspace_id: str | None = None,
) -> VerifyReport:
    tenants = await _target_tenants(session_factory, workspace_id)
    report = VerifyReport()
    for tid in tenants:
        async with tenant_session(session_factory, tid) as session:
            rows = list(
                (
                    await session.execute(
                        select(SkillBlob.content_sha256, SkillBlob.size_bytes)
                        .where(
                            SkillBlob.tenant_id == tid,
                            SkillBlob.storage == "s3",
                        )
                        .order_by(SkillBlob.content_sha256.asc())
                    )
                ).all()
            )
        if not rows:
            continue
        # Session is closed before S3 calls so no DB transaction stays idle
        # in transaction across network I/O.
        listed = await client.list(build_tenant_prefix(key_prefix, tid), deadline=None)
        by_key = {obj.key: obj for obj in listed}
        workspace_faults: list[tuple[str, str]] = []
        for digest, expected_size in rows:
            report.checked += 1
            key = build_skill_object_key(key_prefix, tid, digest)
            info = by_key.get(key)
            fault_reason: str | None = None
            if info is None:
                fault_reason = "missing"
            elif info.size_bytes != int(expected_size):
                fault_reason = (
                    f"size_mismatch (expected={expected_size}, got={info.size_bytes})"
                )
            elif deep:
                try:
                    raw = await client.get(
                        key, max_bytes=int(expected_size) + 1, deadline=None
                    )
                except ObjectNotFoundError:
                    fault_reason = "missing"
                except ObjectCorruptError as exc:
                    fault_reason = f"corrupt ({exc})"
                else:
                    if len(raw) != int(expected_size):
                        fault_reason = (
                            f"size_mismatch (expected={expected_size}, got={len(raw)})"
                        )
                    elif hashlib.sha256(raw).hexdigest() != digest:
                        fault_reason = "sha256_mismatch"

            if fault_reason is not None:
                workspace_faults.append((digest, fault_reason))

        if workspace_faults:
            async with tenant_session(session_factory, tid) as session:
                for digest, fault_reason in workspace_faults:
                    skills = await _affected_skills_for_blob(session, tid, digest)
                    report.faults.append(
                        VerifyFault(
                            tenant_id=tid,
                            content_sha256=digest,
                            reason=fault_reason,
                            skills=skills,
                        )
                    )
    return report


def _parse_key(
    key: str, clean_prefix: str
) -> tuple[Literal["probe", "blob", "unknown"], str | None, str | None]:
    rel = key
    if clean_prefix:
        head = f"{clean_prefix}/"
        if not key.startswith(head):
            return "unknown", None, None
        rel = key[len(head) :]
    parts = rel.split("/")
    if len(parts) == 2 and parts[0] == ".probe" and parts[1]:
        return "probe", None, parts[1]
    if len(parts) == 2 and _SHA256_RE.fullmatch(parts[1]):
        try:
            parsed = uuid.UUID(parts[0])
        except ValueError:
            return "unknown", None, None
        if str(parsed) == parts[0].lower():
            return "blob", parts[0], parts[1]
    return "unknown", None, None


async def sweep_objects(
    session_factory: async_sessionmaker[AsyncSession],
    client: ObjectClient,
    key_prefix: str,
    *,
    bucket: str = "",
    execute: bool = False,
    whole_bucket: bool = False,
    now: datetime | None = None,
) -> SweepReport:
    clean_prefix = normalize_skill_s3_prefix(key_prefix)
    if not clean_prefix and not whole_bucket:
        raise CommandRefused(
            "Refusing to sweep with an empty SKILL_S3_PREFIX; pass --whole-bucket "
            "explicitly if this bucket is dedicated to Switch skill blobs."
        )
    known = set(await all_tenant_ids(session_factory))
    report = SweepReport(
        bucket=bucket,
        prefix=clean_prefix,
        known_workspaces=len(known),
        executed=execute,
    )
    list_prefix = f"{clean_prefix}/" if clean_prefix else ""
    objects = await client.list(list_prefix, deadline=None)
    current_time = now or datetime.now(UTC)

    blobs_by_tenant: dict[str, list[tuple[str, str]]] = {}

    error_msg: str | None = None
    try:
        for obj in objects:
            kind, tid, digest = _parse_key(obj.key, clean_prefix)
            if kind == "probe":
                if (
                    obj.last_modified is not None
                    and current_time - obj.last_modified > _PROBE_MAX_AGE
                ):
                    if execute:
                        failed = await client.delete_many([obj.key], deadline=None)
                        if failed:
                            report.failed_deletes.extend(failed)
                        else:
                            report.deleted_stale_probes.append(obj.key)
                    else:
                        report.deleted_stale_probes.append(obj.key)
                else:
                    report.kept_fresh_probes.append(obj.key)
            elif kind == "blob" and tid is not None and digest is not None:
                blobs_by_tenant.setdefault(tid, []).append((obj.key, digest))
            else:
                report.unrecognized_keys.append(obj.key)

        # Unified placeholder-locked path for EVERY workspace ID (known or newly
        # created during the run): if the workspace exists, the placeholder
        # serializes against any concurrent/uncommitted save; if the workspace is
        # truly gone, the foreign key to `tenants` rejects the placeholder,
        # proving nothing can be saved there.
        for tid, items in sorted(blobs_by_tenant.items()):
            for key, digest in items:
                async with tenant_session(session_factory, tid) as session:
                    await session.execute(
                        text("SET LOCAL idle_in_transaction_session_timeout = 0")
                    )
                    row = (
                        await session.execute(
                            select(SkillBlob.storage).where(
                                SkillBlob.tenant_id == tid,
                                SkillBlob.content_sha256 == digest,
                            )
                        )
                    ).scalar_one_or_none()
                    if row == "s3":
                        continue
                    if row is None:
                        if not execute:
                            if tid in known:
                                report.deleted_orphans.append(key)
                            else:
                                report.deleted_unknown_workspace_objects.append(key)
                            continue
                        insert_placeholder = (
                            pg_insert(SkillBlob)
                            .values(
                                tenant_id=tid,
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
                            try:
                                inserted = (
                                    await session.execute(insert_placeholder)
                                ).scalar_one_or_none()
                            except IntegrityError as exc:
                                if (
                                    getattr(exc.orig, "sqlstate", None)
                                    == _FOREIGN_KEY_VIOLATION
                                ):
                                    await session.rollback()
                                    failed = await client.delete_many(
                                        [key], deadline=None
                                    )
                                    if failed:
                                        report.failed_deletes.extend(failed)
                                    else:
                                        report.deleted_unknown_workspace_objects.append(
                                            key
                                        )
                                    continue
                                raise
                            if inserted is not None:
                                failed = await client.delete_many([key], deadline=None)
                                if failed:
                                    report.failed_deletes.extend(failed)
                                else:
                                    report.deleted_orphans.append(key)
                        finally:
                            await session.rollback()
                    elif row == "db":
                        if not execute:
                            report.deleted_db_leftovers.append(key)
                            continue
                        # DB leftover: lock row FOR UPDATE so migrate cannot flip it to s3 meanwhile.
                        try:
                            locked_storage = (
                                await session.execute(
                                    select(SkillBlob.storage)
                                    .where(
                                        SkillBlob.tenant_id == tid,
                                        SkillBlob.content_sha256 == digest,
                                    )
                                    .with_for_update()
                                )
                            ).scalar_one_or_none()
                            if locked_storage == "db":
                                failed = await client.delete_many([key], deadline=None)
                                if failed:
                                    report.failed_deletes.extend(failed)
                                else:
                                    report.deleted_db_leftovers.append(key)
                        finally:
                            await session.rollback()
    except BaseException as exc:
        error_msg = str(exc)
        raise
    finally:
        if execute:
            with no_tenant():
                async with session_factory() as session:
                    await record_server_audit_event(
                        session,
                        actor_user_id=None,
                        action=ServerAuditAction.SKILL_STORAGE_SWEPT,
                        target_type="skill_storage",
                        target_id=clean_prefix or "*",
                        details={
                            "bucket": bucket,
                            "prefix": clean_prefix,
                            "deleted_orphans": len(report.deleted_orphans),
                            "deleted_db_leftovers": len(report.deleted_db_leftovers),
                            "deleted_unknown_workspace_objects": len(
                                report.deleted_unknown_workspace_objects
                            ),
                            "deleted_stale_probes": len(report.deleted_stale_probes),
                            "failed_deletes": len(report.failed_deletes),
                            "unrecognized_keys": len(report.unrecognized_keys),
                            **({"error": error_msg} if error_msg is not None else {}),
                            PLATFORM_OPERATOR_COMMAND: True,
                        },
                    )
                    await session.commit()

    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=COMMAND,
        description="Inspect, migrate, verify, and sweep optional S3 skill blob storage.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    sub.add_parser("check", help="Validate settings and run the S3 permission probe.")

    status_p = sub.add_parser(
        "status", help="Show per-workspace and total skill blobs in DB vs S3."
    )
    status_p.add_argument(
        "--workspace", default=None, help="Filter to one workspace ID."
    )

    mig_p = sub.add_parser(
        "migrate",
        help="Migrate skill blobs between database and S3 (dry-run by default).",
    )
    mig_p.add_argument(
        "--to",
        dest="target",
        choices=("s3", "database"),
        required=True,
        help="Target storage backend.",
    )
    mig_p.add_argument("--workspace", default=None, help="Filter to one workspace ID.")
    mig_p.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help=f"Concurrent files to migrate (1..{_MAX_CONCURRENCY}, default 4).",
    )
    mig_p.add_argument(
        "--execute",
        action="store_true",
        help="Perform the migration (without this flag, prints a dry-run plan).",
    )

    ver_p = sub.add_parser("verify", help="Verify S3 objects for all s3-backed rows.")
    ver_p.add_argument(
        "--deep",
        action="store_true",
        help="Download each object and verify its SHA-256 hash.",
    )
    ver_p.add_argument("--workspace", default=None, help="Filter to one workspace ID.")

    sw_p = sub.add_parser(
        "sweep",
        help="Remove orphaned S3 objects and stale probe objects (dry-run by default).",
    )
    sw_p.add_argument(
        "--execute",
        action="store_true",
        help="Delete eligible objects (without this flag, prints a dry-run report).",
    )
    sw_p.add_argument(
        "--whole-bucket",
        action="store_true",
        help="Allow sweeping when SKILL_S3_PREFIX is empty.",
    )
    return parser


async def _run_command(config: SwitchConfig, args: argparse.Namespace) -> int:
    try:
        if args.subcommand == "check":
            if not config.db_require_restricted_role:
                raise CommandRefused(
                    "switch-skill-storage requires the restricted database role "
                    "(DB_REQUIRE_RESTRICTED_ROLE=true / postgresql.requireRestrictedRole=true)."
                )
            configure_skill_storage(config)
            try:
                client, prefix = _require_object_client()
                await probe_object_client(client, prefix=prefix)
                print(
                    json.dumps(
                        {
                            "status": "ok",
                            "storage": config.skill_storage,
                            "bucket": config.skill_s3_bucket,
                            "prefix": prefix,
                        },
                        indent=2,
                    )
                )
                return 0
            finally:
                reset_skill_blob_store()

        async with database(config, restricted=True) as session_factory:
            if args.subcommand == "status":
                rows = await status_report(session_factory, workspace_id=args.workspace)
                payload = {
                    "workspaces": [
                        {
                            "tenant_id": w.tenant_id,
                            "db_files": w.db_files,
                            "db_bytes": w.db_bytes,
                            "s3_files": w.s3_files,
                            "s3_bytes": w.s3_bytes,
                        }
                        for w in rows
                    ],
                    "totals": {
                        "db_files": sum(w.db_files for w in rows),
                        "db_bytes": sum(w.db_bytes for w in rows),
                        "s3_files": sum(w.s3_files for w in rows),
                        "s3_bytes": sum(w.s3_bytes for w in rows),
                    },
                }
                print(json.dumps(payload, indent=2))
                return 0

            if args.subcommand == "migrate":
                client, prefix = _require_object_client()
                if args.target == "database" and config.skill_storage == "s3":
                    print(
                        "Warning: SKILL_STORAGE is currently 's3'; new saves will "
                        "keep writing to S3 so this migration cannot finish until "
                        "SKILL_STORAGE=database is rolled out.",
                        file=sys.stderr,
                    )
                mig_report = await migrate_blobs(
                    session_factory,
                    client,
                    prefix,
                    target=args.target,
                    workspace_id=args.workspace,
                    concurrency=args.concurrency,
                    execute=args.execute,
                )
                mig_payload: dict[str, Any] = {
                    "target": mig_report.target,
                    "executed": mig_report.executed,
                    **(
                        {"moved": mig_report.moved}
                        if mig_report.executed
                        else {"would_move": mig_report.would_move}
                    ),
                    "skipped": mig_report.skipped,
                    "by_workspace": mig_report.by_workspace,
                    "faults": [
                        {
                            "tenant_id": f.tenant_id,
                            "content_sha256": f.content_sha256,
                            "reason": f.reason,
                            "skills": f.skills,
                        }
                        for f in mig_report.faults
                    ],
                }
                print(json.dumps(mig_payload, indent=2))
                return 1 if mig_report.faults else 0

            if args.subcommand == "verify":
                client, prefix = _require_object_client()
                ver_report = await verify_blobs(
                    session_factory,
                    client,
                    prefix,
                    deep=args.deep,
                    workspace_id=args.workspace,
                )
                print(
                    json.dumps(
                        {
                            "checked": ver_report.checked,
                            "faults": [
                                {
                                    "tenant_id": f.tenant_id,
                                    "content_sha256": f.content_sha256,
                                    "reason": f.reason,
                                    "skills": f.skills,
                                }
                                for f in ver_report.faults
                            ],
                        },
                        indent=2,
                    )
                )
                return 1 if ver_report.faults else 0

            if args.subcommand == "sweep":
                client, prefix = _require_object_client()
                known = await all_tenant_ids(session_factory)
                print(
                    f"Sweeping bucket={config.skill_s3_bucket!r} prefix={prefix!r} "
                    f"known_workspaces={len(known)} execute={args.execute}",
                    file=sys.stderr,
                )
                sw_report = await sweep_objects(
                    session_factory,
                    client,
                    prefix,
                    bucket=config.skill_s3_bucket or "",
                    execute=args.execute,
                    whole_bucket=args.whole_bucket,
                )
                print(
                    json.dumps(
                        {
                            "bucket": sw_report.bucket,
                            "prefix": sw_report.prefix,
                            "known_workspaces": sw_report.known_workspaces,
                            "executed": sw_report.executed,
                            "deleted_orphans": len(sw_report.deleted_orphans),
                            "deleted_db_leftovers": len(sw_report.deleted_db_leftovers),
                            "deleted_unknown_workspace_objects": len(
                                sw_report.deleted_unknown_workspace_objects
                            ),
                            "deleted_stale_probes": len(sw_report.deleted_stale_probes),
                            "failed_deletes": sw_report.failed_deletes,
                            "kept_fresh_probes": len(sw_report.kept_fresh_probes),
                            "unrecognized_keys": sw_report.unrecognized_keys,
                        },
                        indent=2,
                    )
                )
                return 1 if sw_report.failed_deletes else 0
    except ObjectStorageError as exc:
        print_refusal(CommandRefused(str(exc)))
        return 1
    except (CommandRefused, RuntimeRoleError) as exc:
        print_refusal(
            exc if isinstance(exc, CommandRefused) else CommandRefused(str(exc))
        )
        return 1

    print_refusal(CommandRefused(f"Unknown subcommand: {args.subcommand}"))
    return 1


def main() -> None:
    run(_parser(), _run_command)
