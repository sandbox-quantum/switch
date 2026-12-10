"""Data retention against real Postgres.

What a mock could not show: that deleting a message takes its attachment rows
with it by cascade, that a room emptied by retention keeps numbering above
what it had, that a stored file still quoted by a kept message survives, and
that one workspace's window never reaches another's rows.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.attachments import ATTACHMENT_GROUP_KEY
from switch_core.db.models import (
    CONTROLLER_ENROLLMENT_KEY_TYPE,
    TENANT_ZERO_ID,
    Agent,
    AgentController,
    AgentControllerEnrollmentCode,
    AgentControllerOperation,
    AgentEventRow,
    ApiKey,
    ApprovalRequest,
    BridgeMessageMap,
    ChatOperation,
    Client,
    CollaborationBridge,
    Invitation,
    MediaBlob,
    Message,
    MessageAttachment,
    MessagingInstallState,
    Room,
    Tenant,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.retention_store import RetentionStore
from switch_core.retention import service as retention_service
from switch_core.retention.health import RetentionJob, SweepHealth
from switch_core.retention.service import RetentionService
from switch_core.tenant_context import tenant_scope

NOW = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
BUDGET = timedelta(minutes=5)
UPLOAD_TTL = timedelta(days=1)
OTHER_TENANT = "retention-other-tenant"


async def _user(session: AsyncSession, name: str) -> User:
    user = User(name=name, email=f"{name}@example.invalid", role="user")
    session.add(user)
    await session.flush()
    return user


async def _room(session: AsyncSession, name: str, *, archived: bool = False) -> Room:
    room = Room(
        transport_room_id=f"!{name}-{uuid.uuid4().hex[:8]}:test",
        name=name,
        description=name,
        archived_at=NOW - timedelta(days=500) if archived else None,
    )
    session.add(room)
    await session.flush()
    return room


async def _message(
    session: AsyncSession,
    room: Room,
    event_id: str,
    *,
    age_days: float,
    attachment_uri: str | None = None,
) -> Message:
    attachments = (
        []
        if attachment_uri is None
        else [
            MessageAttachment(
                uri=attachment_uri,
                filename="f.txt",
                mimetype="text/plain",
                size=1,
            )
        ]
    )
    return await MessageStore().create(
        session,
        Message(
            room_id=room.id,
            transport_event_id=event_id,
            sender_id="@sender:test",
            event_type="m.room.message",
            msgtype="m.text",
            body=event_id,
            content={"msgtype": "m.text", "body": event_id},
            sent_at=NOW - timedelta(days=age_days),
        ),
        attachments,
    )


async def _blob(session: AsyncSession, uri: str, *, age_days: float) -> None:
    session.add(
        MediaBlob(
            uri=uri,
            content_type="text/plain",
            filename="f.txt",
            size=1,
            data=b"x",
            created_at=NOW - timedelta(days=age_days),
        )
    )
    await session.flush()


async def _event_ids(session: AsyncSession) -> set[str]:
    return set((await session.execute(select(Message.transport_event_id))).scalars())


async def _set_policy(
    session_factory: async_sessionmaker[AsyncSession], days: int, tenant_id: str
) -> None:
    async with tenant_session(session_factory, tenant_id) as session:
        user = await _user(session, f"policy-{uuid.uuid4().hex[:6]}")
        await RetentionStore().set_policy(
            session, message_retention_days=days, user_id=user.id
        )
        await session.commit()


class TestMessages:
    async def test_without_a_policy_nothing_is_deleted(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session, "forever")
            await _message(session, room, "$ancient", age_days=3000)
            await session.commit()

        result = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)

        async with session_factory() as session:
            assert await _event_ids(session) == {"$ancient"}
        assert result.messages == 0

    async def test_messages_older_than_the_window_go_in_every_room_archived_too(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            active = await _room(session, "active")
            archived = await _room(session, "archived", archived=True)
            await _message(session, active, "$old-active", age_days=31)
            await _message(session, active, "$new-active", age_days=29)
            await _message(session, archived, "$old-archived", age_days=400)
            await session.commit()
        await _set_policy(session_factory, 30, TENANT_ZERO_ID)

        result = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)

        async with session_factory() as session:
            assert await _event_ids(session) == {"$new-active"}
        assert result.messages == 2
        assert not result.backlog

    async def test_attachments_and_bridge_mappings_go_with_their_message(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session, "files")
            await _message(
                session, room, "$old", age_days=60, attachment_uri="switch-media://old"
            )
            client = Client(
                transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
                display_name="bridge",
                type="bridge",
            )
            session.add(client)
            await session.flush()
            bridge = CollaborationBridge(
                type="mattermost",
                display_name="MM",
                client_id=client.id,
                status="active",
            )
            session.add(bridge)
            await session.flush()
            for event_id in ("$old", "$unrelated"):
                session.add(
                    BridgeMessageMap(
                        bridge_id=bridge.id,
                        external_channel_id="chan",
                        transport_event_id=event_id,
                        external_post_id=f"post{event_id}",
                    )
                )
            await session.commit()
        await _set_policy(session_factory, 30, TENANT_ZERO_ID)

        await RetentionService(session_factory, staged_upload_ttl=UPLOAD_TTL).apply(
            NOW, BUDGET
        )

        async with session_factory() as session:
            attachments = await session.scalar(
                select(func.count()).select_from(MessageAttachment)
            )
            mapped = set(
                (
                    await session.execute(select(BridgeMessageMap.transport_event_id))
                ).scalars()
            )
        assert attachments == 0
        assert mapped == {"$unrelated"}

    async def test_agents_copies_go_with_their_message_files_sent_together_too(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session, "copies")
            for event_id in ("$part-1", "$part-2"):
                await MessageStore().create(
                    session,
                    Message(
                        room_id=room.id,
                        transport_event_id=event_id,
                        sender_id="@sender:test",
                        event_type="m.room.message",
                        msgtype="m.file",
                        body=event_id,
                        content={
                            "msgtype": "m.file",
                            "body": event_id,
                            ATTACHMENT_GROUP_KEY: {"id": "group-1", "count": 2},
                        },
                        sent_at=NOW - timedelta(days=60),
                    ),
                    [],
                )
            await _message(session, room, "$old-single", age_days=60)
            recent = await _message(session, room, "$recent", age_days=1)
            agent = await _agent(session)
            for seq, key in enumerate(("group-1", "$old-single", "$recent"), start=1):
                session.add(
                    AgentEventRow(
                        agent_id=agent.id,
                        seq=seq,
                        room_id=room.id,
                        room_seq=recent.seq,
                        message_key=key,
                        type="message",
                        payload={"body": key},
                        notifiable=True,
                    )
                )
            await session.commit()
        await _set_policy(session_factory, 30, TENANT_ZERO_ID)

        await RetentionService(session_factory, staged_upload_ttl=UPLOAD_TTL).apply(
            NOW, BUDGET
        )

        async with session_factory() as session:
            kept = set(
                (await session.execute(select(AgentEventRow.message_key))).scalars()
            )
        assert kept == {"$recent"}

    async def test_another_workspaces_window_does_not_reach_this_one(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            session.add(Tenant(id=OTHER_TENANT, slug=OTHER_TENANT, name=OTHER_TENANT))
            await session.commit()
        async with session_factory() as session:
            room = await _room(session, "tenant-zero")
            await _message(session, room, "$zero-old", age_days=60)
            await session.commit()
        async with tenant_session(session_factory, OTHER_TENANT) as session:
            room = await _room(session, "other")
            await _message(session, room, "$other-old", age_days=60)
            await session.commit()
        await _set_policy(session_factory, 30, OTHER_TENANT)

        with tenant_scope(OTHER_TENANT):
            await RetentionService(session_factory, staged_upload_ttl=UPLOAD_TTL).apply(
                NOW, BUDGET
            )
        with tenant_scope(TENANT_ZERO_ID):
            await RetentionService(session_factory, staged_upload_ttl=UPLOAD_TTL).apply(
                NOW, BUDGET
            )

        async with session_factory() as session:
            assert await _event_ids(session) == {"$zero-old"}


class TestNumbering:
    async def test_a_room_emptied_by_retention_keeps_numbering_above_what_it_had(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = MessageStore()
        async with session_factory() as session:
            room = await _room(session, "emptied")
            for index in range(3):
                await _message(session, room, f"$old{index}", age_days=60)
            await session.commit()
            head_before = await store.head_seq(session, room.id)
        await _set_policy(session_factory, 30, TENANT_ZERO_ID)

        await RetentionService(session_factory, staged_upload_ttl=UPLOAD_TTL).apply(
            NOW, BUDGET
        )

        async with session_factory() as session:
            head_after = await store.head_seq(session, room.id)
            fresh = await _message(session, room, "$fresh", age_days=0)
            await session.commit()
        assert head_before == head_after == 3
        assert fresh.seq == 4

    async def test_reconstructed_history_does_not_lower_the_floor(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = MessageStore()
        async with session_factory() as session:
            room = await _room(session, "backfilled")
            await store.create_historical(
                session,
                Message(
                    room_id=room.id,
                    transport_event_id="$history",
                    sender_id="@sender:test",
                    event_type="m.room.message",
                    msgtype="m.text",
                    body="history",
                    content={"msgtype": "m.text", "body": "history"},
                    sent_at=NOW - timedelta(days=90),
                ),
                [],
            )
            await session.commit()
        await _set_policy(session_factory, 30, TENANT_ZERO_ID)

        await RetentionService(session_factory, staged_upload_ttl=UPLOAD_TTL).apply(
            NOW, BUDGET
        )

        async with session_factory() as session:
            refreshed = await session.get(Room, room.id)
            assert refreshed is not None
            assert refreshed.seq_floor == 0
            assert await store.head_seq(session, room.id) == 0

    async def test_a_sender_does_not_wait_on_a_deletion_and_numbers_above_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A deletion of the room's newest row, uncommitted, holds the room's
        row lock; a send to the room goes ahead meanwhile, and neither
        reissues a position."""
        store = MessageStore()
        async with session_factory() as session:
            room = await _room(session, "busy")
            await _message(session, room, "$newest", age_days=0)
            await session.commit()
            room_id = room.id

        async with (
            tenant_session(session_factory, TENANT_ZERO_ID) as deleting,
            session_factory() as sending,
        ):
            await store.delete_sent_by(
                deleting, transport_user_id="@sender:test", limit=10
            )
            async with asyncio.timeout(5):
                sent = await _message(sending, room, "$during", age_days=0)
                await sending.commit()
            await deleting.commit()

        async with session_factory() as session:
            after = await _message(session, room, "$after", age_days=0)
            await session.commit()
            seqs = (
                await session.execute(
                    select(Message.seq).where(Message.room_id == room_id)
                )
            ).scalars()
        assert sent.seq == 2
        assert after.seq == 3
        assert sorted(seqs) == [2, 3]

    async def test_rooms_are_locked_in_id_order_whatever_order_the_messages_came(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            first, second = await _room(session, "one"), await _room(session, "two")
            later, earlier = sorted([first, second], key=lambda r: r.id, reverse=True)
            await _message(session, later, "$older", age_days=90)
            await _message(session, earlier, "$newer", age_days=60)
            await session.commit()
        updated: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
            if statement.lstrip().upper().startswith("UPDATE ROOMS"):
                updated.extend(p for p in parameters if p in {first.id, second.id})

        async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
            engine = session.bind.sync_engine  # type: ignore[union-attr]
            event.listen(engine, "before_cursor_execute", record)
            try:
                await MessageStore().delete_sent_before(session, NOW, limit=10)
            finally:
                event.remove(engine, "before_cursor_execute", record)
            await session.rollback()

        assert updated == [earlier.id, later.id]


class TestMedia:
    async def test_only_old_files_nothing_refers_to_are_deleted(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session, "media")
            await _blob(session, "switch-media://quoted", age_days=10)
            await _message(
                session,
                room,
                "$kept",
                age_days=1,
                attachment_uri="switch-media://quoted",
            )
            await _blob(session, "switch-media://orphan", age_days=10)
            await _blob(session, "switch-media://just-uploaded", age_days=0.1)
            await session.commit()

        result = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)

        async with session_factory() as session:
            uris = set((await session.execute(select(MediaBlob.uri))).scalars())
        assert uris == {"switch-media://quoted", "switch-media://just-uploaded"}
        assert result.media == 1

    async def test_a_file_goes_once_the_last_message_quoting_it_is_deleted(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room = await _room(session, "media-expiry")
            await _blob(session, "switch-media://shared", age_days=90)
            await _message(
                session, room, "$a", age_days=60, attachment_uri="switch-media://shared"
            )
            await _message(
                session, room, "$b", age_days=10, attachment_uri="switch-media://shared"
            )
            await session.commit()
        await _set_policy(session_factory, 30, TENANT_ZERO_ID)

        await RetentionService(session_factory, staged_upload_ttl=UPLOAD_TTL).apply(
            NOW, BUDGET
        )
        async with session_factory() as session:
            assert (
                await session.scalar(select(func.count()).select_from(MediaBlob)) == 1
            )

        await RetentionService(session_factory, staged_upload_ttl=UPLOAD_TTL).apply(
            NOW + timedelta(days=21), BUDGET
        )
        async with session_factory() as session:
            assert (
                await session.scalar(select(func.count()).select_from(MediaBlob)) == 0
            )


async def _staged_upload(
    session: AsyncSession, user: User, room: Room, uri: str, *, age_days: float
) -> None:
    session.add(
        ChatOperation(
            user_id=user.id,
            request_id=f"upload:{uuid.uuid4().hex}",
            kind="upload",
            payload_hash="hash",
            state="done",
            room_id=room.id,
            result={
                "uri": uri,
                "filename": "f.txt",
                "mimetype": "text/plain",
                "size": 1,
            },
            created_at=NOW - timedelta(days=age_days),
        )
    )
    await session.flush()


class TestStagedUploads:
    async def test_an_upload_no_message_used_goes_after_its_time_and_its_file_with_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            user = await _user(session, "stager")
            room = await _room(session, "staged")
            await _blob(session, "switch-media://unsent", age_days=2)
            await _staged_upload(
                session, user, room, "switch-media://unsent", age_days=2
            )
            await _blob(session, "switch-media://fresh", age_days=0.5)
            await _staged_upload(
                session, user, room, "switch-media://fresh", age_days=0.5
            )
            await session.commit()

        result = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)

        async with session_factory() as session:
            uris = set((await session.execute(select(MediaBlob.uri))).scalars())
            staged = set(
                (
                    await session.execute(
                        select(ChatOperation.result["uri"].astext).where(
                            ChatOperation.kind == "upload"
                        )
                    )
                ).scalars()
            )
        assert uris == {"switch-media://fresh"}
        assert staged == {"switch-media://fresh"}
        assert (result.uploads, result.media) == (1, 1)

    async def test_an_upload_a_message_used_is_kept_however_old(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            user = await _user(session, "sender")
            room = await _room(session, "sent")
            await _blob(session, "switch-media://sent", age_days=30)
            await _staged_upload(
                session, user, room, "switch-media://sent", age_days=30
            )
            await _message(
                session,
                room,
                "$sent",
                age_days=29,
                attachment_uri="switch-media://sent",
            )
            await session.commit()

        result = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)

        async with session_factory() as session:
            assert (
                await session.scalar(select(func.count()).select_from(MediaBlob)) == 1
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ChatOperation)
                    .where(ChatOperation.kind == "upload")
                )
                == 1
            )
        assert (result.uploads, result.media) == (0, 0)

    async def test_the_time_is_the_setting(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            user = await _user(session, "hourly")
            room = await _room(session, "hourly")
            await _staged_upload(
                session, user, room, "switch-media://two-hours", age_days=2 / 24
            )
            await session.commit()

        kept = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)
        gone = await RetentionService(
            session_factory, staged_upload_ttl=timedelta(hours=1)
        ).apply(NOW, BUDGET)

        assert (kept.uploads, gone.uploads) == (0, 1)


async def _agent(session: AsyncSession) -> Agent:
    name = f"agent-{uuid.uuid4().hex[:6]}"
    user = await _user(session, name)
    api_key = ApiKey(
        user_id=user.id,
        key_hash=f"hash-{name}",
        encrypted_key="enc",
        label=name,
        type="agent",
    )
    client = Client(transport_user_id=f"@{name}:test", display_name=name, type="agent")
    session.add_all([api_key, client])
    await session.flush()
    agent = Agent(
        name=name,
        description=name,
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={"connection_model": "always_on"},
        client_id=client.id,
        api_key_id=api_key.id,
    )
    session.add(agent)
    await session.flush()
    return agent


class TestLeftovers:
    async def test_settled_approvals_go_after_the_grace_and_owed_answers_stay(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        old = NOW - timedelta(days=31)
        async with session_factory() as session:
            agent = await _agent(session)
            for request_id, state, delivered, updated in (
                ("closed-old", "closed", None, old),
                ("delivered-old", "answered", old, old),
                ("owed-old", "answered", None, old),
                ("open-old", "open", None, old),
                ("closed-recent", "closed", None, NOW - timedelta(days=1)),
            ):
                session.add(
                    ApprovalRequest(
                        agent_id=agent.id,
                        session_id="s1",
                        request_id=request_id,
                        turn_id="t1",
                        kind="approval",
                        title=request_id,
                        options=[],
                        questions=[],
                        state=state,
                        delivered_at=delivered,
                        updated_at=updated,
                    )
                )
            await session.commit()

        result = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)

        async with session_factory() as session:
            left = set(
                (await session.execute(select(ApprovalRequest.request_id))).scalars()
            )
        assert left == {"owed-old", "open-old", "closed-recent"}
        assert result.approvals == 2

    async def test_lapsed_invitations_and_expired_install_links_go_after_the_grace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            user = await _user(session, "inviter")
            for label, expires, revoked in (
                ("expired-old", NOW - timedelta(days=31), None),
                ("revoked-old", NOW + timedelta(days=1), NOW - timedelta(days=31)),
                ("expired-recent", NOW - timedelta(days=1), None),
                ("live", NOW + timedelta(days=1), None),
            ):
                session.add(
                    Invitation(
                        role="member",
                        email=f"{label}@example.invalid",
                        token_hash=label,
                        expires_at=expires,
                        uses_remaining=1,
                        revoked_at=revoked,
                        created_by=user.id,
                    )
                )
            for expires in (NOW - timedelta(days=31), NOW - timedelta(days=1)):
                session.add(
                    MessagingInstallState(
                        platform="slack", created_by_user_id=user.id, expires_at=expires
                    )
                )
            await session.commit()

        result = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)

        async with session_factory() as session:
            hashes = set(
                (await session.execute(select(Invitation.token_hash))).scalars()
            )
            states = await session.scalar(
                select(func.count()).select_from(MessagingInstallState)
            )
        assert hashes == {"expired-recent", "live"}
        assert states == 1
        assert (result.invitations, result.install_states) == (2, 1)

    async def test_finished_controller_operations_go_after_the_grace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        old = NOW - timedelta(days=31)
        recent = NOW - timedelta(days=1)
        async with session_factory() as session:
            owner = await _user(session, "owner")
            controller = AgentController(
                owner_id=owner.id, name="laptop", kind="console"
            )
            session.add(controller)
            await session.flush()
            for kind, state, created, updated in (
                ("succeeded-old", "succeeded", old, old),
                ("failed-old", "failed", old, old),
                ("expired-old", "expired", old, old),
                ("cancelled-old", "cancelled", old, old),
                ("pending-old", "pending", old, old),
                ("succeeded-recent", "succeeded", old, recent),
                ("claimed-recent", "claimed", recent, recent),
            ):
                session.add(
                    AgentControllerOperation(
                        controller_id=controller.id,
                        kind=kind,
                        params={},
                        state=state,
                        result={"outcome": "succeeded", "output": {"log": "x" * 1000}}
                        if state == "succeeded"
                        else None,
                        created_by=owner.id,
                        created_at=created,
                        updated_at=updated,
                    )
                )
            await session.commit()

        result = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)

        async with session_factory() as session:
            left = set(
                (await session.execute(select(AgentControllerOperation.kind))).scalars()
            )
        assert left == {"succeeded-recent", "claimed-recent"}
        assert result.operations == 5

    async def test_enrollment_codes_that_expired_unused_go_with_their_credential(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            user = await _user(session, "enroller")
            for label, expires, used in (
                ("expired", NOW - timedelta(minutes=1), None),
                ("live", NOW + timedelta(minutes=10), None),
                ("used", NOW - timedelta(days=1), NOW - timedelta(days=2)),
            ):
                key = ApiKey(
                    user_id=user.id,
                    key_hash=label,
                    encrypted_key=label,
                    label=label,
                    type=CONTROLLER_ENROLLMENT_KEY_TYPE,
                )
                session.add(key)
                await session.flush()
                session.add(
                    AgentControllerEnrollmentCode(
                        owner_id=user.id,
                        api_key_id=None if used else key.id,
                        expires_at=expires,
                        used_at=used,
                    )
                )
            await session.commit()

        result = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)

        async with session_factory() as session:
            keys = set(
                (
                    await session.execute(
                        select(ApiKey.key_hash).where(
                            ApiKey.type == CONTROLLER_ENROLLMENT_KEY_TYPE
                        )
                    )
                ).scalars()
            )
            codes = set(
                (
                    await session.execute(
                        select(AgentControllerEnrollmentCode.expires_at)
                    )
                ).scalars()
            )
        assert keys == {"live", "used"}
        assert codes == {NOW + timedelta(minutes=10), NOW - timedelta(days=1)}
        assert result.enrollment_codes == 1


class _RecordedHealth(SweepHealth):
    """Which jobs a pass recorded as failed."""

    def __init__(self) -> None:
        super().__init__(lambda: 0.0)
        self.passes: dict[str, bool] = {}

    def record(self, job: RetentionJob, *, failed: bool) -> None:
        self.passes[job] = failed


class TestPass:
    async def test_a_failing_step_does_not_stop_the_others(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async with session_factory() as session:
            await _blob(session, "switch-media://orphan", age_days=10)
            await session.commit()
        await _set_policy(session_factory, 30, TENANT_ZERO_ID)

        async def broken(*args: object, **kwargs: object) -> list[str]:
            raise RuntimeError("deleting messages is broken")

        monkeypatch.setattr(MessageStore, "delete_sent_before", broken)
        result = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)

        assert result.failed == ("messages",)
        assert result.media == 1

    async def test_each_job_s_pass_is_recorded_failed_or_not(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _set_policy(session_factory, 30, TENANT_ZERO_ID)

        async def broken(*args: object, **kwargs: object) -> list[str]:
            raise RuntimeError("deleting messages is broken")

        monkeypatch.setattr(MessageStore, "delete_sent_before", broken)
        health = _RecordedHealth()
        await retention_service.retain_once(session_factory, NOW, {}, health)

        assert health.passes == {
            "messages": True,
            "disconnected_rooms": False,
            "uploads": False,
            "media": False,
            "leftovers": False,
            "audit_history": False,
        }

    async def test_a_pass_that_cannot_list_tenants_fails_every_tenant_job(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def broken(*args: object) -> list[str]:
            raise RuntimeError("the database is away")

        monkeypatch.setattr(retention_service, "all_tenant_ids", broken)
        health = _RecordedHealth()
        await retention_service.retain_once(session_factory, NOW, {}, health)

        assert health.passes == {
            "messages": True,
            "disconnected_rooms": True,
            "uploads": True,
            "media": True,
            "leftovers": True,
            "audit_history": False,
        }

    async def test_a_pass_out_of_time_stops_after_a_batch_and_says_so(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(retention_service, "MESSAGE_BATCH", 2)
        async with session_factory() as session:
            room = await _room(session, "backlog")
            for index in range(5):
                await _message(session, room, f"$old{index}", age_days=60)
            await session.commit()
        await _set_policy(session_factory, 30, TENANT_ZERO_ID)

        first = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, timedelta(0))
        rest = await RetentionService(
            session_factory, staged_upload_ttl=UPLOAD_TTL
        ).apply(NOW, BUDGET)

        assert (first.messages, first.backlog) == (2, True)
        assert (rest.messages, rest.backlog) == (3, False)


class TestPolicy:
    async def test_two_first_saves_at_once_both_succeed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            user = await _user(session, "racer")
            await session.commit()
            user_id = user.id

        async def save(days: int) -> None:
            async with session_factory() as session:
                await RetentionStore().set_policy(
                    session, message_retention_days=days, user_id=user_id
                )
                await session.commit()

        await asyncio.gather(save(30), save(90))

        async with session_factory() as session:
            policy = await RetentionStore().get_policy(session)
        assert policy is not None
        assert policy.message_retention_days in (30, 90)
