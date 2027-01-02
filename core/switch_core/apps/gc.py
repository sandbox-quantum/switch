"""Periodic garbage collection for Switch Apps storage and public sandboxes.

Runs on a background interval (default 15 minutes) across every workspace:
1. Sweeps expired `app_uploads`, orphaned room-item files, and unreferenced
   `app_blobs` (`AppFileStore.sweep`).
2. Drains `app_object_deletions` in S3 via `ItemFiles.delete_queued_objects`.
3. Reaps expired `public_sandboxes` (and their temporary guest rooms/users).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, select

from switch_core.db.models import PublicSandbox, Room, User
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.app_file_store import AppFileStore
from switch_core.db.tenant_lookup import all_tenant_ids

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.apps.item_files import ItemFiles

logger = logging.getLogger(__name__)

SWEEP_INTERVAL_SECONDS = 15 * 60


async def sweep_tenant_apps(
    session_factory: async_sessionmaker[AsyncSession],
    item_files: ItemFiles | None,
    tenant_id: str,
) -> int:
    """Sweep one workspace's orphaned app files/blobs, expired sandboxes, and
    queued S3 object deletions. Returns the number of expired sandboxes reaped."""
    files = AppFileStore()
    now = datetime.now(UTC)
    reaped = 0
    async with tenant_session(session_factory, tenant_id) as session:
        await files.sweep(session)
        expired_ids = list(
            await session.scalars(
                select(PublicSandbox.id).where(
                    PublicSandbox.tenant_id == tenant_id,
                    PublicSandbox.expires_at < now,
                )
            )
        )
        if expired_ids:
            await session.execute(
                delete(Room).where(
                    Room.tenant_id == tenant_id,
                    Room.sandbox_id.in_(expired_ids),
                )
            )
            await session.execute(
                delete(User).where(User.sandbox_id.in_(expired_ids))
            )
            await session.execute(
                delete(PublicSandbox).where(
                    PublicSandbox.tenant_id == tenant_id,
                    PublicSandbox.id.in_(expired_ids),
                )
            )
            reaped = len(expired_ids)
        await session.commit()
    if item_files is not None:
        await item_files.delete_queued_objects(tenant_id)
    return reaped


async def sweep_all_apps(
    session_factory: async_sessionmaker[AsyncSession],
    item_files: ItemFiles | None,
) -> int:
    """Sweep every workspace once; returns total expired sandboxes reaped."""
    total_reaped = 0
    for tenant_id in await all_tenant_ids(session_factory):
        try:
            total_reaped += await sweep_tenant_apps(
                session_factory, item_files, tenant_id
            )
        except Exception:
            logger.exception("Apps GC sweep failed for tenant %s", tenant_id)
    return total_reaped


async def run_apps_gc_loop(
    session_factory: async_sessionmaker[AsyncSession],
    item_files: ItemFiles | None,
    *,
    interval_seconds: float = SWEEP_INTERVAL_SECONDS,
) -> None:
    """Background task that runs `sweep_all_apps` every `interval_seconds`."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            reaped = await sweep_all_apps(session_factory, item_files)
            if reaped:
                logger.info("Apps GC sweep reaped %d expired public sandboxes", reaped)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Apps GC sweep iteration failed")
