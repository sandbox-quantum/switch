"""Data retention: deleting what a workspace no longer keeps.

A pass runs hourly as owned work (`own_retention`): one process runs it for
every tenant at a time, and another takes over when it stops. Over each tenant
it does three things, each in its own short transactions so a large backlog
never holds a long lock, and each whether or not the others failed:

1. If the workspace has a retention policy, deletes room messages older than
   its window, from every room, archived ones included. Their attachment rows
   go with them, and the record of which platform post carried each.
2. Deletes Console chat uploads that no message used within the staged
   upload time (`chat_staged_upload_ttl_seconds`), whatever the policy.
3. Deletes stored files nothing refers to any more, whether their messages
   were deleted by step 1, their uploads by step 2, or by deleting a room.
   This runs whatever the policy: an orphaned file is not something any
   workspace chose to keep. A pass looks at up to `MEDIA_EXAMINED_PER_PASS`
   of the tenant's files, from where the last pass stopped, and starts again
   from the oldest once it reaches the newest: with nothing to delete it
   reads that many rows, not every file, and every file is still looked at
   again within a few passes. A process that takes retention over starts
   each tenant at a random place, so handovers do not keep the sweep at the
   oldest files.
4. Deletes settled approval requests, lapsed invitations, expired install
   links and finished controller operations once `SETTLED_GRACE` has passed,
   and enrollment codes as soon as they expire unused.

After the tenants, it purges the audit history of workspaces deleted more than
`AUDIT_HISTORY_HORIZON` ago (`retention/audit_history.py`), and the records of
identity-provider sessions no sign-in can stand on any more
(`IDENTITY_SESSION_HORIZON`). A live workspace's
audit log and usage records are never touched; `docs/design/data-retention.md`
says why, and what retention does not yet cover.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.identity_session_store import IdentitySessionStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.retention_store import (
    MEDIA_START,
    MediaPlace,
    RetentionStore,
)
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.ownership import Fence, OwnedKind, Ownership
from switch_core.retention.audit_history import (
    purge_deleted_workspace_history,
    purge_expired_organization_audit_history,
)
from switch_core.retention.health import (
    RETENTION_PASS_JOBS,
    TENANT_JOBS,
    RetentionJob,
    SweepHealth,
)
from switch_core.retention.platform_deletes import PlatformDeletions
from switch_core.tenant_context import no_tenant, tenant_scope

logger = logging.getLogger(__name__)

#: How long a settled approval, lapsed invitation, expired install link or
#: finished controller operation is kept, so an operator asking what happened
#: to one can still see it.
SETTLED_GRACE = timedelta(days=30)
#: How old an unreferenced file must be before it is deleted; see
#: `retention_store._FILES_AFTER`.
MEDIA_GRACE = timedelta(days=1)
MESSAGE_BATCH = 1000
#: Files looked at, and so at most deleted, in one transaction.
MEDIA_BATCH = 100
UPLOAD_BATCH = 1000
#: The most files one pass looks at in a tenant (see the module's step 2).
MEDIA_EXAMINED_PER_PASS = 50_000
#: How long one tenant's pass may spend deleting before it stops and leaves
#: the rest to the next pass, so one workspace with a large backlog (the first
#: pass after a short window is set on a long-lived workspace) does not hold
#: up every other workspace's.
TENANT_BUDGET = timedelta(minutes=2)
PASS_EVERY_SECONDS = 3600.0
#: How long after this process takes retention on it waits before its first
#: pass, so a rolling deploy, which hands it from pod to pod, is not a pass on
#: each.
FIRST_PASS_AFTER_SECONDS = 600.0


@dataclass(frozen=True)
class RetentionPass:
    messages: int
    uploads: int
    media: int
    approvals: int
    invitations: int
    install_states: int
    operations: int
    enrollment_codes: int
    backlog: bool
    failed: tuple[RetentionJob, ...]
    tasks: int = 0
    documents: int = 0
    disconnected_rooms_purged: int = 0


class RetentionService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        media_places: dict[str, MediaPlace] | None = None,
        *,
        staged_upload_ttl: timedelta = MEDIA_GRACE,
    ) -> None:
        """`media_places` keeps where the file sweep got to in each tenant
        from one pass to the next, and a tenant not in it yet starts at a
        random place (`_media_start`). Without it a pass starts at the oldest.
        `staged_upload_ttl` is how long an unsent Console chat upload is kept:
        by default as long as any other file nothing refers to."""
        self._sessions = session_factory
        self._staged_upload_ttl = staged_upload_ttl
        self._messages = MessageStore()
        self._retention = RetentionStore()
        self._remembers = media_places is not None
        self._media_places = {} if media_places is None else media_places

    async def apply(self, now: datetime, budget: timedelta) -> RetentionPass:
        """One retention pass over the bound tenant.

        Each step runs whether or not the one before it failed: a message
        deletion that keeps failing must not also stop files and leftovers
        being cleaned up. A failure is logged with its traceback and named in
        the result.
        """
        tenant_id = require_tenant_id()
        deadline = time.monotonic() + budget.total_seconds()
        failed: list[RetentionJob] = []

        messages, message_backlog = 0, False
        tasks = documents = 0
        try:
            async with tenant_session(self._sessions, tenant_id) as db:
                policy = await self._retention.get_policy(db)
            if policy is not None:
                cutoff = now - timedelta(days=policy.message_retention_days)
                messages, message_backlog = await self._delete_messages(
                    tenant_id,
                    cutoff,
                    deadline,
                )
                async with tenant_session(self._sessions, tenant_id) as db, db.begin():
                    tasks = await self._retention.delete_tasks_before(db, cutoff)
                    documents = await self._retention.delete_documents_before(
                        db, cutoff
                    )
        except Exception:
            logger.exception(
                "Retention could not delete messages and room artifacts in tenant %s",
                tenant_id,
            )
            failed.append("messages")

        disconnected_rooms_purged = 0
        disconnected_room_failed = False
        try:
            async with tenant_session(self._sessions, tenant_id) as db:
                due_rooms = await self._retention.rooms_due_for_disconnect_purge(
                    db, now
                )
        except Exception:
            logger.exception(
                "Retention could not list disconnected rooms in tenant %s", tenant_id
            )
            disconnected_room_failed = True
            due_rooms = []

        if due_rooms:
            deleter = PlatformDeletions()
            for room_id, disconnected_at in due_rooms:
                try:
                    await deleter.delete_room_messages(
                        self._sessions,
                        tenant_id,
                        room_id,
                        sent_before=disconnected_at,
                    )
                    async with (
                        tenant_session(self._sessions, tenant_id) as db,
                        db.begin(),
                    ):
                        await self._retention.delete_room_artifacts(
                            db, room_id, created_before=disconnected_at
                        )
                        await self._retention.clear_room_disconnect_purge(db, room_id)
                    disconnected_rooms_purged += 1
                except Exception:
                    logger.exception(
                        "Retention could not purge disconnected room %s in tenant %s",
                        room_id,
                        tenant_id,
                    )
                    disconnected_room_failed = True
        if disconnected_room_failed:
            failed.append("disconnected_rooms")

        uploads, upload_backlog = 0, False
        try:
            uploads, upload_backlog = await self._delete_staged_uploads(
                tenant_id, now - self._staged_upload_ttl, deadline
            )
        except Exception:
            logger.exception(
                "Retention could not delete unsent chat uploads in tenant %s",
                tenant_id,
            )
            failed.append("uploads")

        media, media_backlog = 0, False
        try:
            media, media_backlog = await self._delete_media(
                tenant_id, now - MEDIA_GRACE, deadline
            )
        except Exception:
            logger.exception("Retention could not sweep files in tenant %s", tenant_id)
            failed.append("media")

        approvals = invitations = install_states = operations = 0
        enrollment_codes = 0
        settled_before = now - SETTLED_GRACE
        try:
            async with tenant_session(self._sessions, tenant_id) as db, db.begin():
                approvals = await self._retention.delete_settled_approvals(
                    db, settled_before
                )
                invitations = await self._retention.delete_lapsed_invitations(
                    db, settled_before
                )
                install_states = await self._retention.delete_expired_install_states(
                    db, settled_before
                )
                operations = await self._retention.delete_finished_operations(
                    db, settled_before
                )
                enrollment_codes = (
                    await self._retention.delete_expired_enrollment_codes(db, now)
                )
        except Exception:
            logger.exception(
                "Retention could not prune leftover records in tenant %s", tenant_id
            )
            failed.append("leftovers")

        result = RetentionPass(
            messages=messages,
            uploads=uploads,
            media=media,
            approvals=approvals,
            invitations=invitations,
            install_states=install_states,
            operations=operations,
            enrollment_codes=enrollment_codes,
            backlog=message_backlog or upload_backlog or media_backlog,
            failed=tuple(failed),
            tasks=tasks,
            documents=documents,
            disconnected_rooms_purged=disconnected_rooms_purged,
        )
        if result.backlog:
            logger.warning(
                "Retention in tenant %s ran out of time with more to delete; "
                "the next pass continues (%s)",
                tenant_id,
                result,
            )
        elif (
            messages
            or tasks
            or documents
            or disconnected_rooms_purged
            or uploads
            or media
            or approvals
            or invitations
            or install_states
            or operations
            or enrollment_codes
        ):
            logger.info("Retention in tenant %s: %s", tenant_id, result)
        return result

    async def _delete_messages(
        self, tenant_id: str, cutoff: datetime, deadline: float
    ) -> tuple[int, bool]:
        deleted = 0
        while True:
            async with tenant_session(self._sessions, tenant_id) as db, db.begin():
                batch = await self._messages.delete_sent_before(
                    db, cutoff, limit=MESSAGE_BATCH
                )
                await self._retention.delete_bridge_mappings(db, batch.event_ids)
                await self._retention.delete_agent_copies(db, batch.message_keys)
            deleted += len(batch.event_ids)
            if len(batch.event_ids) < MESSAGE_BATCH:
                return deleted, False
            if time.monotonic() >= deadline:
                return deleted, True

    async def _delete_staged_uploads(
        self, tenant_id: str, created_before: datetime, deadline: float
    ) -> tuple[int, bool]:
        deleted = 0
        while True:
            async with tenant_session(self._sessions, tenant_id) as db, db.begin():
                count = await self._retention.delete_expired_staged_uploads(
                    db, created_before=created_before, limit=UPLOAD_BATCH
                )
            deleted += count
            if count < UPLOAD_BATCH:
                return deleted, False
            if time.monotonic() >= deadline:
                return deleted, True

    async def _media_start(self, tenant_id: str) -> MediaPlace:
        """Where a tenant's file sweep starts when this process has no place for
        it: the oldest file for a one-off pass, and a random point between the
        oldest and the newest for the owned loop. Each process that takes
        retention over starts with no places, so starting each at the oldest
        would look at the oldest files again on every handover and could reach
        the newest only if handovers were rare."""
        if not self._remembers:
            return MEDIA_START
        async with tenant_session(self._sessions, tenant_id) as db:
            span = await self._retention.media_span(db)
        if span is None:
            return MEDIA_START
        oldest, newest = span
        return MediaPlace(oldest + (newest - oldest) * random.random(), "")

    async def _delete_media(
        self, tenant_id: str, created_before: datetime, deadline: float
    ) -> tuple[int, bool]:
        """From where the last pass stopped, up to `MEDIA_EXAMINED_PER_PASS`
        files; past the newest, the next pass starts again at the oldest."""
        deleted = examined = 0
        after = self._media_places.get(tenant_id)
        if after is None:
            after = await self._media_start(tenant_id)
        while True:
            async with tenant_session(self._sessions, tenant_id) as db, db.begin():
                page = await self._retention.delete_unreferenced_media(
                    db, created_before=created_before, after=after, limit=MEDIA_BATCH
                )
            deleted += page.deleted
            examined += page.examined
            if page.last is None or page.examined < MEDIA_BATCH:
                if self._remembers:
                    self._media_places[tenant_id] = MEDIA_START
                return deleted, False
            after = self._media_places[tenant_id] = page.last
            if examined >= MEDIA_EXAMINED_PER_PASS:
                return deleted, False
            if time.monotonic() >= deadline:
                return deleted, True


async def retain_once(
    session_factory: async_sessionmaker[AsyncSession],
    now: datetime,
    media_places: dict[str, MediaPlace],
    health: SweepHealth,
    *,
    staged_upload_ttl: timedelta = MEDIA_GRACE,
) -> None:
    """One pass over every tenant, each bound before it is touched, then the
    purge of deleted workspaces' audit history. Each job's pass is recorded
    in `health` as failed if it failed in any tenant."""
    service = RetentionService(
        session_factory, media_places, staged_upload_ttl=staged_upload_ttl
    )
    failed: set[RetentionJob] = set()
    try:
        tenant_ids = await all_tenant_ids(session_factory)
    except Exception:
        logger.exception("Data retention could not list tenants")
        failed.update(TENANT_JOBS)
        tenant_ids = []
    for tenant_id in tenant_ids:
        with tenant_scope(tenant_id):
            try:
                result = await service.apply(now, TENANT_BUDGET)
            except Exception:
                # One tenant's failure must not stop the others' retention.
                logger.exception("Data retention failed for tenant %s", tenant_id)
                failed.update(TENANT_JOBS)
            else:
                failed.update(result.failed)
    try:
        await purge_deleted_workspace_history(session_factory)
        await purge_expired_organization_audit_history(session_factory)
    except Exception:
        logger.exception("Data retention could not purge expired audit history")
        failed.add("audit_history")
    try:
        await prune_identity_sessions(session_factory, now)
    except Exception:
        logger.exception("Data retention could not prune identity-provider sessions")
        failed.add("leftovers")
    for job in RETENTION_PASS_JOBS:
        health.record(job, failed=job in failed)


async def prune_identity_sessions(
    session_factory: async_sessionmaker[AsyncSession], now: datetime
) -> int:
    """Delete the identity-provider session records past their horizon. The
    table is global, so no tenant is bound."""
    async with session_factory() as db, db.begin():
        pruned = await IdentitySessionStore().prune(db, now)
    if pruned:
        logger.info("Retention pruned %d identity-provider session records", pruned)
    return pruned


async def retention_loop(
    session_factory: async_sessionmaker[AsyncSession],
    health: SweepHealth,
    *,
    staged_upload_ttl: timedelta = MEDIA_GRACE,
) -> None:
    """Retention hourly, the first pass `FIRST_PASS_AFTER_SECONDS` after this
    process took it on, as a task of its own, reporting each job's health
    while it runs (`retention/health.py`).

    Not in the session-activity upkeep loop, which also expires approval
    requests every few seconds: a long retention pass there would hold up
    what unblocks a stuck session.
    """
    media_places: dict[str, MediaPlace] = {}
    health.start(RETENTION_PASS_JOBS)
    try:
        with no_tenant():
            await asyncio.sleep(FIRST_PASS_AFTER_SECONDS)
            while True:
                try:
                    await retain_once(
                        session_factory,
                        datetime.now(UTC),
                        media_places,
                        health,
                        staged_upload_ttl=staged_upload_ttl,
                    )
                except Exception:
                    logger.exception("Data retention pass failed")
                await asyncio.sleep(PASS_EVERY_SECONDS)
    finally:
        health.stop(RETENTION_PASS_JOBS)


# Owned work (`ownership.py`), as the session-activity sweeps are: one process
# runs retention for every tenant, and the next takes over when it stops or
# dies, rather than every process running it on its own clock. Its health is
# reported by the process that holds it, and by no other.
RETENTION_KIND = "data_retention"
RETENTION_KEY = "all"


def own_retention(
    ownership: Ownership,
    session_factory: async_sessionmaker[AsyncSession],
    health: SweepHealth,
    *,
    staged_upload_ttl: timedelta = MEDIA_GRACE,
) -> OwnedKind:
    """Register retention as owned work, wanted by this process; it runs here
    only while it holds it."""
    running: dict[str, asyncio.Task[None]] = {}

    def launch(key: str) -> None:
        task = asyncio.create_task(
            retention_loop(
                session_factory, health, staged_upload_ttl=staged_upload_ttl
            ),
            name="data-retention",
        )
        running[key] = task
        task.add_done_callback(lambda done: ended(key, done))

    def ended(key: str, task: asyncio.Task[None]) -> None:
        if task.cancelled() or running.get(key) is not task:
            return
        logger.error(
            "Data retention stopped unexpectedly; restarting",
            exc_info=task.exception(),
        )
        launch(key)

    async def start(key: str, fence: Fence) -> None:
        launch(key)

    async def stop(key: str) -> None:
        task = running.pop(key, None)
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    kind = ownership.kind(RETENTION_KIND, start=start, stop=stop)
    kind.want(RETENTION_KEY)
    return kind
