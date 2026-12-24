"""What data retention reads and deletes, for the bound tenant.

The workspace's policy lives here, and so does every deletion retention makes
apart from messages themselves, which `MessageStore.delete_sent_before` owns
because deleting them has to keep the room's numbering intact. Erasing a
person and following a platform's deletions (`retention/platform_deletes.py`)
clean up after the messages they delete with the same methods.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import (
    CursorResult,
    Result,
    Text,
    and_,
    delete,
    func,
    literal_column,
    or_,
    select,
    text,
    update,
)
from sqlalchemy import cast as cast_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import (
    AgentControllerEnrollmentCode,
    AgentControllerOperation,
    AgentEventRow,
    ApiKey,
    ApprovalRequest,
    BridgeMessageMap,
    Document,
    Invitation,
    Message,
    MessagingInstallState,
    PendingAttachmentGroup,
    PendingDecision,
    Room,
    Task,
    TenantRetentionPolicy,
    package_documents,
    require_tenant_id,
    room_documents,
)
from switch_core.db.stores.agent_controller_operation_store import OPEN_STATES
from switch_core.db.stores.message_store import DeletedMessages

#: A stored file no attachment names and no staged chat upload is still
#: waiting to send, for a `media_blobs` row aliased `b`. Shared with erasing a
#: person, which deletes files by the same rule without the age condition. A
#: staged upload no message used goes after a while
#: (`delete_expired_staged_uploads`), and its file becomes one of these.
UNREFERENCED_BLOB = """
    NOT EXISTS (
        SELECT 1 FROM message_attachments a
        WHERE a.tenant_id = b.tenant_id AND a.uri = b.uri)
    AND NOT EXISTS (
        SELECT 1 FROM chat_operations o
        WHERE o.tenant_id = b.tenant_id AND o.kind = 'upload'
          AND o.result->>'uri' = b.uri)
"""

# Console chat uploads staged before `created_before` that no message
# carries: each operation row names a file no attachment does.
_EXPIRED_STAGED_UPLOADS = """
    DELETE FROM chat_operations o
    WHERE o.tenant_id = :tenant_id
      AND (o.user_id, o.request_id) IN (
          SELECT s.user_id, s.request_id FROM chat_operations s
          WHERE s.tenant_id = :tenant_id
            AND s.kind = 'upload'
            AND s.created_at < :created_before
            AND NOT EXISTS (
                SELECT 1 FROM message_attachments a
                WHERE a.tenant_id = s.tenant_id AND a.uri = s.result->>'uri')
          ORDER BY s.created_at
          LIMIT :limit)
"""

# The bound tenant's next stored files after a place, in the order the sweep
# walks them (`ix_media_blobs_tenant_created`), each with whether nothing
# refers to it. A blob is written before the message that carries it, in a
# separate transaction, so it is only looked at once it has had time to gain
# one (`created_before`).
_FILES_AFTER = f"""
    SELECT b.id, b.created_at, ({UNREFERENCED_BLOB}) AS unreferenced
    FROM (
        SELECT f.id, f.uri, f.tenant_id, f.created_at FROM media_blobs f
        WHERE f.tenant_id = :tenant_id
          AND f.created_at < :created_before
          AND (f.created_at, f.id) > (:after_at, :after_id)
        ORDER BY f.created_at, f.id
        LIMIT :limit
    ) b
    ORDER BY b.created_at, b.id
"""


@dataclass(frozen=True)
class MediaPlace:
    """Where the orphaned-file sweep has got to in a tenant's files: the last
    one it looked at."""

    created_at: datetime
    id: str


#: Before every file.
MEDIA_START = MediaPlace(datetime.min.replace(tzinfo=UTC), "")


@dataclass(frozen=True)
class MediaPage:
    """One page of the sweep: how many files it looked at, how many of them
    it deleted, and the last one it looked at (None when there were none)."""

    examined: int
    deleted: int
    last: MediaPlace | None


def _rowcount(result: Result[Any]) -> int:
    return cast("CursorResult[Any]", result).rowcount


class RetentionStore:
    async def get_policy(self, session: AsyncSession) -> TenantRetentionPolicy | None:
        return await session.get(TenantRetentionPolicy, require_tenant_id())

    async def set_policy(
        self, session: AsyncSession, *, message_retention_days: int, user_id: str
    ) -> TenantRetentionPolicy:
        """Set the window, creating the policy or replacing it in one statement,
        so two people saving a first policy at once do not collide."""
        statement = (
            insert(TenantRetentionPolicy)
            .values(
                tenant_id=require_tenant_id(),
                message_retention_days=message_retention_days,
                updated_by_user_id=user_id,
            )
            .on_conflict_do_update(
                index_elements=[TenantRetentionPolicy.tenant_id],
                set_={
                    "message_retention_days": message_retention_days,
                    "updated_by_user_id": user_id,
                    "updated_at": func.now(),
                },
            )
            .returning(TenantRetentionPolicy)
        )
        result = await session.execute(
            statement, execution_options={"populate_existing": True}
        )
        return result.scalar_one()

    async def clear_policy(self, session: AsyncSession) -> bool:
        """Remove the policy, so messages are kept forever. Whether there was one."""
        result = await session.execute(
            delete(TenantRetentionPolicy).where(
                TenantRetentionPolicy.tenant_id == require_tenant_id()
            )
        )
        return _rowcount(result) > 0

    async def count_messages_before(
        self, session: AsyncSession, cutoff: datetime
    ) -> int:
        """How many of the bound tenant's messages a cutoff would delete."""
        result = await session.execute(
            select(func.count())
            .select_from(Message)
            .where(Message.tenant_id == require_tenant_id(), Message.sent_at < cutoff)
        )
        return int(result.scalar_one())

    async def delete_tasks_before(self, session: AsyncSession, cutoff: datetime) -> int:
        """Delete finalized tasks of the bound tenant finalised before `cutoff`.
        Open/in-progress tasks are never deleted by the message retention window."""
        result = await session.execute(
            delete(Task).where(
                Task.tenant_id == require_tenant_id(),
                Task.finalised_at.is_not(None),
                Task.finalised_at < cutoff,
            )
        )
        return _rowcount(result)

    async def delete_documents_before(
        self, session: AsyncSession, cutoff: datetime
    ) -> int:
        """Delete room-scoped documents of the bound tenant created before
        `cutoff`, detaching their room and package join rows first. Workspace
        library documents (`room_id IS NULL`) are left untouched."""
        tenant_id = require_tenant_id()
        doc_ids = list(
            (
                await session.execute(
                    select(Document.id).where(
                        Document.tenant_id == tenant_id,
                        Document.room_id.is_not(None),
                        Document.created_at < cutoff,
                    )
                )
            ).scalars()
        )
        if not doc_ids:
            return 0
        await session.execute(
            delete(room_documents).where(
                room_documents.c.tenant_id == tenant_id,
                room_documents.c.document_id.in_(doc_ids),
            )
        )
        await session.execute(
            delete(package_documents).where(
                package_documents.c.tenant_id == tenant_id,
                package_documents.c.document_id.in_(doc_ids),
            )
        )
        result = await session.execute(
            delete(Document).where(
                Document.tenant_id == tenant_id,
                Document.id.in_(doc_ids),
            )
        )
        return _rowcount(result)

    async def delete_bridge_mappings(
        self, session: AsyncSession, transport_event_ids: Collection[str]
    ) -> int:
        """Forget which platform posts carried these (deleted) messages."""
        if not transport_event_ids:
            return 0
        result = await session.execute(
            delete(BridgeMessageMap).where(
                BridgeMessageMap.tenant_id == require_tenant_id(),
                BridgeMessageMap.transport_event_id.in_(list(transport_event_ids)),
            )
        )
        return _rowcount(result)

    async def delete_agent_copies(
        self, session: AsyncSession, deleted: DeletedMessages
    ) -> None:
        """Delete the copies of these (deleted) messages stored as events for
        agents (`agent_events`), which would otherwise outlive them until the
        event retention sweep: those keyed as `DeletedMessages.message_keys`,
        and those passed to an agent as context while it worked, which store
        no key and name their message by its event id."""
        if not deleted.event_ids:
            return
        await session.execute(
            delete(AgentEventRow).where(
                AgentEventRow.tenant_id == require_tenant_id(),
                or_(
                    AgentEventRow.message_key.in_(list(deleted.message_keys)),
                    and_(
                        AgentEventRow.message_key.is_(None),
                        AgentEventRow.type == "message",
                        AgentEventRow.room_id.in_(list(deleted.room_ids)),
                        AgentEventRow.payload["payload"]["message_id"].astext.in_(
                            deleted.event_ids
                        ),
                    ),
                ),
            )
        )

    async def delete_pending_decisions(
        self, session: AsyncSession, message_keys: Collection[str]
    ) -> None:
        """Drop the questions to the decision service about these (deleted)
        messages, so nothing is decided, and nobody answers, for a message
        that is no longer there."""
        if not message_keys:
            return
        await session.execute(
            delete(PendingDecision).where(
                PendingDecision.tenant_id == require_tenant_id(),
                PendingDecision.message_key.in_(list(message_keys)),
            )
        )

    async def delete_pending_attachment_groups(
        self,
        session: AsyncSession,
        room_ids: Collection[str],
        group_ids: Collection[str],
    ) -> None:
        """Forget the multi-file posts among `group_ids` still assembling in
        `room_ids`, whose files were deleted, so none is decided later with
        the files that are left."""
        if not room_ids or not group_ids:
            return
        await session.execute(
            delete(PendingAttachmentGroup).where(
                PendingAttachmentGroup.tenant_id == require_tenant_id(),
                PendingAttachmentGroup.room_id.in_(list(room_ids)),
                PendingAttachmentGroup.group_id.in_(list(group_ids)),
            )
        )

    async def replace_agent_copy_bodies(
        self, session: AsyncSession, message: Message, message_key: str, body: str
    ) -> None:
        """Make the copies of an edited message stored as events for agents
        (`agent_events`) say `body`, so an agent reading one from now on is not
        handed the old words: those keyed as `DeletedMessages.message_keys`,
        and those passed to an agent as context while it worked, which store
        no key and name the message by its event id."""
        await session.execute(
            update(AgentEventRow)
            .where(
                AgentEventRow.tenant_id == require_tenant_id(),
                AgentEventRow.type == "message",
                or_(
                    AgentEventRow.message_key == message_key,
                    and_(
                        AgentEventRow.message_key.is_(None),
                        AgentEventRow.room_id == message.room_id,
                        AgentEventRow.payload["payload"]["message_id"].astext
                        == message.transport_event_id,
                    ),
                ),
            )
            .values(
                payload=func.jsonb_set(
                    AgentEventRow.payload,
                    literal_column("'{payload,body}'"),
                    func.to_jsonb(cast_(body, Text)),
                )
            )
        )

    async def delete_unreferenced_files(
        self, session: AsyncSession, uris: Collection[str]
    ) -> int:
        """Delete the stored files among `uris` that nothing refers to now.

        No grace period, unlike `delete_unreferenced_media`: the caller knows
        each was attached to a message it just deleted, so none is an upload
        still waiting for its message.
        """
        if not uris:
            return 0
        result = await session.execute(
            text(
                f"""
                DELETE FROM media_blobs b
                WHERE b.tenant_id = :t AND b.uri = ANY(:uris)
                  AND {UNREFERENCED_BLOB}
                """
            ),
            {"t": require_tenant_id(), "uris": list(uris)},
        )
        return _rowcount(result)

    async def media_span(
        self, session: AsyncSession
    ) -> tuple[datetime, datetime] | None:
        """When the bound tenant's oldest and newest stored files were made, or
        None when it has none: two ends of `ix_media_blobs_tenant_created`."""
        oldest, newest = (
            await session.execute(
                text(
                    "SELECT min(created_at), max(created_at) FROM media_blobs "
                    "WHERE tenant_id = :tenant_id"
                ),
                {"tenant_id": require_tenant_id()},
            )
        ).one()
        if oldest is None or newest is None:
            return None
        return oldest, newest

    async def delete_unreferenced_media(
        self,
        session: AsyncSession,
        *,
        created_before: datetime,
        after: MediaPlace,
        limit: int,
    ) -> MediaPage:
        """Look at up to `limit` stored files after `after`, and delete those
        nothing refers to any more."""
        rows = (
            await session.execute(
                text(_FILES_AFTER),
                {
                    "tenant_id": require_tenant_id(),
                    "created_before": created_before,
                    "after_at": after.created_at,
                    "after_id": after.id,
                    "limit": limit,
                },
            )
        ).all()
        if not rows:
            return MediaPage(examined=0, deleted=0, last=None)
        ids = [row.id for row in rows if row.unreferenced]
        if ids:
            await session.execute(
                text("DELETE FROM media_blobs WHERE id = ANY(:ids)"), {"ids": ids}
            )
        last = rows[-1]
        return MediaPage(
            examined=len(rows),
            deleted=len(ids),
            last=MediaPlace(created_at=last.created_at, id=last.id),
        )

    async def delete_expired_staged_uploads(
        self, session: AsyncSession, *, created_before: datetime, limit: int
    ) -> int:
        """Delete up to `limit` Console chat uploads staged before
        `created_before` that no message uses. Their files are then
        unreferenced, for `delete_unreferenced_media`."""
        result = await session.execute(
            text(_EXPIRED_STAGED_UPLOADS),
            {
                "tenant_id": require_tenant_id(),
                "created_before": created_before,
                "limit": limit,
            },
        )
        return _rowcount(result)

    async def delete_settled_approvals(
        self, session: AsyncSession, before: datetime
    ) -> int:
        """Delete approval requests that were settled before `before`.

        Settled means nothing still waits on the row: closed, or answered or
        expired and already delivered to the agent. An answer still owed to an
        agent is kept however old it is.
        """
        result = await session.execute(
            delete(ApprovalRequest).where(
                ApprovalRequest.tenant_id == require_tenant_id(),
                ApprovalRequest.updated_at < before,
                (ApprovalRequest.state == "closed")
                | (
                    ApprovalRequest.state.in_(("answered", "expired"))
                    & ApprovalRequest.delivered_at.is_not(None)
                ),
            )
        )
        await session.execute(
            text(
                """
                DELETE FROM approval_request_posts p
                WHERE p.tenant_id = :tenant_id AND p.created_at < :before
                  AND NOT EXISTS (
                      SELECT 1 FROM approval_requests r
                      WHERE r.tenant_id = p.tenant_id AND r.agent_id = p.agent_id
                        AND r.session_id = p.session_id
                        AND r.request_id = p.request_id)
                """
            ),
            {"tenant_id": require_tenant_id(), "before": before},
        )
        return _rowcount(result)

    async def delete_lapsed_invitations(
        self, session: AsyncSession, before: datetime
    ) -> int:
        """Delete invitations that expired or were revoked before `before`."""
        result = await session.execute(
            delete(Invitation).where(
                Invitation.tenant_id == require_tenant_id(),
                (Invitation.expires_at < before) | (Invitation.revoked_at < before),
            )
        )
        return _rowcount(result)

    async def delete_finished_operations(
        self, session: AsyncSession, before: datetime
    ) -> int:
        """Delete controller operations that finished before `before`, and any
        still open that were created before it: an open operation expires an
        hour after it was created, so one that old is not going to finish."""
        result = await session.execute(
            delete(AgentControllerOperation).where(
                AgentControllerOperation.tenant_id == require_tenant_id(),
                AgentControllerOperation.updated_at < before,
                AgentControllerOperation.state.not_in(OPEN_STATES)
                | (AgentControllerOperation.created_at < before),
            )
        )
        return _rowcount(result)

    async def delete_expired_enrollment_codes(
        self, session: AsyncSession, before: datetime
    ) -> int:
        """Delete controller enrollment codes a person issued that expired
        unused before `before`, and the credential each was. A code a Switch
        Cloud machine was given is its machine's to replace, and is left."""
        lapsed = (
            AgentControllerEnrollmentCode.tenant_id == require_tenant_id(),
            AgentControllerEnrollmentCode.used_at.is_(None),
            AgentControllerEnrollmentCode.expires_at < before,
            AgentControllerEnrollmentCode.machine_workspace_id.is_(None),
        )
        await session.execute(
            delete(ApiKey).where(
                ApiKey.tenant_id == require_tenant_id(),
                ApiKey.id.in_(
                    select(AgentControllerEnrollmentCode.api_key_id).where(*lapsed)
                ),
            )
        )
        result = await session.execute(
            delete(AgentControllerEnrollmentCode).where(*lapsed)
        )
        return _rowcount(result)

    async def delete_expired_install_states(
        self, session: AsyncSession, before: datetime
    ) -> int:
        """Delete messaging install states that expired before `before`.

        A state is single-use evidence only while its signed token could still
        be presented; once it has expired a replay is refused whether or not
        the row is there.
        """
        result = await session.execute(
            delete(MessagingInstallState).where(
                MessagingInstallState.tenant_id == require_tenant_id(),
                MessagingInstallState.expires_at < before,
            )
        )
        return _rowcount(result)

    async def rooms_due_for_disconnect_purge(
        self, session: AsyncSession, now: datetime
    ) -> list[tuple[str, datetime | None]]:
        """Rooms whose messaging app was uninstalled/disconnected and whose
        grace period (`messages_purge_after`) has elapsed, with each room's
        `bridge_disconnected_at` timestamp."""
        result = await session.execute(
            select(Room.id, Room.bridge_disconnected_at).where(
                Room.tenant_id == require_tenant_id(),
                Room.messages_purge_after.is_not(None),
                Room.messages_purge_after <= now,
            )
        )
        return [(row[0], row[1]) for row in result.all()]

    async def clear_room_disconnect_purge(
        self, session: AsyncSession, room_id: str
    ) -> None:
        """Mark a flagged disconnected room's scheduled purge as complete."""
        await session.execute(
            update(Room)
            .where(Room.tenant_id == require_tenant_id(), Room.id == room_id)
            .values(messages_purge_after=None)
        )

    async def delete_room_artifacts(
        self,
        session: AsyncSession,
        room_id: str,
        *,
        created_before: datetime | None = None,
    ) -> tuple[int, int]:
        """Delete room-scoped tasks and documents belonging to `room_id`.
        When `created_before` is given, only artifacts created before that
        timestamp are deleted (preserving work created after disconnect)."""
        tenant_id = require_tenant_id()
        task_cond = (Task.tenant_id == tenant_id) & (Task.room_id == room_id)
        if created_before is not None:
            task_cond = task_cond & (Task.created_at < created_before)
        tasks = _rowcount(await session.execute(delete(Task).where(task_cond)))

        doc_cond = (Document.tenant_id == tenant_id) & (Document.room_id == room_id)
        if created_before is not None:
            doc_cond = doc_cond & (Document.created_at < created_before)
        doc_ids = list(
            (await session.execute(select(Document.id).where(doc_cond))).scalars()
        )
        docs = 0
        if doc_ids:
            await session.execute(
                delete(room_documents).where(
                    room_documents.c.tenant_id == tenant_id,
                    room_documents.c.document_id.in_(doc_ids),
                )
            )
            await session.execute(
                delete(package_documents).where(
                    package_documents.c.tenant_id == tenant_id,
                    package_documents.c.document_id.in_(doc_ids),
                )
            )
            docs = _rowcount(
                await session.execute(
                    delete(Document).where(
                        Document.tenant_id == tenant_id,
                        Document.id.in_(doc_ids),
                    )
                )
            )
        return tasks, docs
