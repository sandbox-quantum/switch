"""Single-action account deletion that also deletes everything the person sent."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.deletion import AccountDeletion, Workspace
from switch_core.bridges.resource.service import ResourceService
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    MediaBlob,
    Message,
    MessageAttachment,
    Room,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.db.stores.document_store import DocumentStore
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.package_store import PackageStore
from switch_core.db.stores.reference_store import ReferenceStore
from switch_core.db.stores.reference_type_store import ReferenceTypeStore
from switch_core.db.stores.room_link_store import RoomLinkStore
from switch_core.db.stores.template_store import TemplateStore
from switch_core.db.stores.user_store import UserStore
from switch_core.organization_admin_notices import OrganizationAdminNotices
from switch_core.tenant_context import no_tenant


def _deletion(session_factory: async_sessionmaker[AsyncSession]) -> AccountDeletion:
    protocol = MagicMock()
    protocol.api_key_cache = MagicMock()
    rooms = MagicMock()
    client_lifecycle = MagicMock()
    broker = MagicMock()
    broker.remove_connections = AsyncMock(return_value=[])
    broker.finish_disconnect = AsyncMock(return_value=None)
    resources = ResourceService(
        session_factory=session_factory,
        reference_store=ReferenceStore(),
        reference_type_store=ReferenceTypeStore(),
        document_store=DocumentStore(),
        package_store=PackageStore(),
        room_link_store=RoomLinkStore(),
    )
    sign_in_flows = MagicMock()
    sign_in_flows.discard_for_user = AsyncMock()
    machines = MagicMock()
    machines.machine_refusals = AsyncMock(return_value=[])
    machines.tear_down_machines_of = AsyncMock(return_value=MagicMock(waiting=[]))
    return AccountDeletion(
        session_factory=session_factory,
        users=UserStore(),
        organizations=OrganizationStore(),
        agents=AgentStore(),
        api_keys=ApiKeyStore(),
        templates=TemplateStore(),
        resources=resources,
        rooms=rooms,
        protocol=protocol,
        broker=broker,
        sign_in_flows=sign_in_flows,
        management=MagicMock(),
        clients=client_lifecycle,
        machines=machines,
        admin_notices=OrganizationAdminNotices(
            session_factory,
            mailer=None,
            dashboard_base_url="https://app.example.invalid",
        ),
        admin_email="admin@example.invalid",
    )


@pytest.mark.asyncio
async def test_delete_account_with_delete_messages_erases_console_and_claimed_messages(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    async with tenant_session(session_factory, TENANT_ZERO_ID) as db, db.begin():
        alice = User(name="Alice", email="alice@example.invalid", role="user")
        bob = User(name="Bob", email="bob@example.invalid", role="user")
        db.add_all([alice, bob])
        await db.flush()
        db.add_all(
            [
                TenantMember(tenant_id=TENANT_ZERO_ID, user_id=alice.id, role="member"),
                TenantMember(tenant_id=TENANT_ZERO_ID, user_id=bob.id, role="admin"),
            ]
        )
        room = Room(
            transport_room_id="!general:test",
            name="general",
            description="General",
        )
        alice_member = Client(
            transport_user_id=f"@member-{alice.id}:test",
            display_name="Alice",
            type="member",
            user_id=alice.id,
        )
        bob_member = Client(
            transport_user_id=f"@member-{bob.id}:test",
            display_name="Bob",
            type="member",
            user_id=bob.id,
        )
        bridge_client = Client(
            transport_user_id="@bridge:test",
            display_name="Slack",
            type="collaboration_bridge",
        )
        ext_client = Client(
            transport_user_id="@slack-u1:test",
            display_name="Alice Slack",
            type="external_user",
        )
        unverified_ext_client = Client(
            transport_user_id="@slack-u999:test",
            display_name="Charlie Slack",
            type="external_user",
        )
        db.add_all(
            [
                room,
                alice_member,
                bob_member,
                bridge_client,
                ext_client,
                unverified_ext_client,
            ]
        )
        await db.flush()

        bridge = CollaborationBridge(
            type="slack",
            display_name="Slack",
            client_id=bridge_client.id,
            status="connected",
        )
        db.add(bridge)
        await db.flush()
        ext_user = ExternalUser(
            bridge_id=bridge.id,
            external_user_id="U1",
            external_username="alice",
            client_id=ext_client.id,
        )
        unverified_ext_user = ExternalUser(
            bridge_id=bridge.id,
            external_user_id="U999",
            external_username="charlie",
            client_id=unverified_ext_client.id,
        )
        db.add_all([ext_user, unverified_ext_user])
        await db.flush()
        db.add_all(
            [
                ExternalUserClaim(
                    external_user_id=ext_user.id,
                    user_id=alice.id,
                    verified_at=now,
                ),
                ExternalUserClaim(
                    external_user_id=unverified_ext_user.id,
                    user_id=alice.id,
                    verified_at=None,
                ),
            ]
        )

        blob = MediaBlob(
            uri="switch://media/alice-file",
            content_type="text/plain",
            filename="secret.txt",
            size=5,
            data=b"hello",
        )
        db.add(blob)
        await db.flush()

        msg_alice_console = Message(
            room_id=room.id,
            transport_event_id="$alice-console-1",
            sender_id=alice_member.transport_user_id,
            sender_name="Alice",
            event_type="m.room.message",
            content={"body": "hi from console"},
            sent_at=now,
            seq=1,
        )
        msg_alice_slack = Message(
            room_id=room.id,
            transport_event_id="$alice-slack-1",
            sender_id=ext_client.transport_user_id,
            sender_name="Alice Slack",
            event_type="m.room.message",
            content={"body": "hi from slack"},
            sent_at=now,
            seq=2,
        )
        msg_bob = Message(
            room_id=room.id,
            transport_event_id="$bob-1",
            sender_id=bob_member.transport_user_id,
            sender_name="Bob",
            event_type="m.room.message",
            content={"body": "bob stays"},
            sent_at=now,
            seq=3,
        )
        msg_unverified = Message(
            room_id=room.id,
            transport_event_id="$charlie-unverified-1",
            sender_id=unverified_ext_client.transport_user_id,
            sender_name="Charlie Slack",
            event_type="m.room.message",
            content={"body": "must stay because claim unverified"},
            sent_at=now,
            seq=4,
        )
        db.add_all([msg_alice_console, msg_alice_slack, msg_bob, msg_unverified])
        await db.flush()
        db.add(
            MessageAttachment(
                message_id=msg_alice_console.id,
                position=0,
                uri=blob.uri,
                filename="secret.txt",
                mimetype="text/plain",
                size=5,
            )
        )

    deletion = _deletion(session_factory)
    with no_tenant():
        async with session_factory() as session:
            user = await session.get(User, alice.id)
            assert user is not None
            await deletion.delete(
                session,
                user,
                [Workspace(id=TENANT_ZERO_ID, name="Default", role="member")],
                actor_id=alice.id,
                delete_messages=True,
            )

    with no_tenant():
        async with session_factory() as session:
            assert await session.get(User, alice.id) is None

    async with tenant_session(session_factory, TENANT_ZERO_ID) as db:
        remaining = sorted((await db.scalars(select(Message.transport_event_id))).all())
        assert remaining == ["$bob-1", "$charlie-unverified-1"]
        assert (await db.scalar(select(func.count()).select_from(MediaBlob))) == 0
