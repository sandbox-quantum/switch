"""Who owns the room a channel becomes when someone adds Switch to it.

The platform account that added the app owns it through the Switch user who
linked that account. Otherwise nobody owns it, and only workspace admins may
change it: the platform didn't say who, nobody linked the account, or more than
one person did and nobody can tell which of them it was. Only people still in
the bridge's workspace count.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AuditEvent,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    ExternalUserLinkRequest,
    Room,
    TenantMember,
    User,
)
from switch_core.db.stores.erasure_store import ErasureStore
from switch_core.db.stores.external_user_store import ExternalUserStore


async def _user(
    session: AsyncSession, name: str, tenant_id: str, *, member: bool
) -> str:
    user = User(
        name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@example.invalid", role="user"
    )
    session.add(user)
    await session.flush()
    if member:
        session.add(TenantMember(tenant_id=tenant_id, user_id=user.id, role="member"))
        await session.flush()
    return user.id


async def _bridge_with_account(
    session_factory: async_sessionmaker[AsyncSession],
    claimed_by: list[str],
    former_members: tuple[str, ...] = (),
) -> tuple[str, str]:
    """A Slack bridge and one of its accounts, `UALICE`, linked by `claimed_by`
    (Switch user names). Those in `former_members` have left the bridge's
    workspace. Returns the bridge id and the first claimant's id."""
    async with session_factory() as session:
        consumer = Client(
            transport_user_id=f"@ws-{uuid.uuid4().hex[:6]}:test",
            display_name="ws",
            type="collaboration_bridge",
        )
        person = Client(
            transport_user_id=f"@alice-{uuid.uuid4().hex[:6]}:test",
            display_name="alice",
            type="external_user",
        )
        session.add_all([consumer, person])
        await session.flush()
        bridge = CollaborationBridge(
            type="slack", display_name="Slack", client_id=consumer.id, status="active"
        )
        session.add(bridge)
        await session.flush()
        account = ExternalUser(
            bridge_id=bridge.id,
            external_user_id="UALICE",
            external_username="alice",
            client_id=person.id,
        )
        session.add(account)
        await session.flush()
        first: str | None = None
        for name in claimed_by:
            user_id = await _user(
                session, name, bridge.tenant_id, member=name not in former_members
            )
            first = first or user_id
            session.add(ExternalUserClaim(external_user_id=account.id, user_id=user_id))
        await session.commit()
        return bridge.id, first or ""


def _core(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str
) -> CollaborationCore:
    core = object.__new__(CollaborationCore)
    core._session_factory = session_factory  # type: ignore[assignment]
    core._external_user_store = ExternalUserStore()
    core._bridge_id = bridge_id
    core._bridge_tenant_id = TENANT_ZERO_ID
    return core


class TestTheRoomsOwner:
    async def test_the_linked_user_of_whoever_added_switch(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        bridge_id, alice = await _bridge_with_account(session_factory, ["alice"])

        owner = await _core(session_factory, bridge_id)._owner_from_platform_account(
            "UALICE", "C1"
        )

        assert owner == alice

    @pytest.mark.parametrize(
        ("claimed_by", "added_by"),
        [
            ([], "UALICE"),  # nobody linked the account
            (["alice", "alice-too"], "UALICE"),  # two people did
            (["alice"], None),  # the platform didn't say who
            (["alice"], "USOMEONE"),  # an account Switch hasn't seen
        ],
    )
    async def test_nobody_when_it_cant_tell_who(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        claimed_by: list[str],
        added_by: str | None,
    ) -> None:
        bridge_id, _ = await _bridge_with_account(session_factory, claimed_by)

        owner = await _core(session_factory, bridge_id)._owner_from_platform_account(
            added_by, "C1"
        )

        assert owner is None

    async def test_a_former_member_does_not_own_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        bridge_id, _ = await _bridge_with_account(
            session_factory, ["alice"], former_members=("alice",)
        )

        owner = await _core(session_factory, bridge_id)._owner_from_platform_account(
            "UALICE", "C1"
        )

        assert owner is None

    async def test_a_former_members_claim_does_not_block_the_current_one(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        bridge_id, alice_old = await _bridge_with_account(
            session_factory, ["alice-old", "alice"], former_members=("alice-old",)
        )

        owner = await _core(session_factory, bridge_id)._owner_from_platform_account(
            "UALICE", "C1"
        )

        assert owner is not None and owner != alice_old


class TestWhyARoomHasNoOwner:
    async def test_an_unlinked_account_is_logged_with_its_channel(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        bridge_id, _ = await _bridge_with_account(session_factory, [])

        with caplog.at_level("WARNING"):
            await _core(session_factory, bridge_id)._owner_from_platform_account(
                "UALICE", "C1"
            )

        assert "C1" in caplog.text and "not linked" in caplog.text

    async def test_a_shared_account_is_logged(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        bridge_id, _ = await _bridge_with_account(
            session_factory, ["alice", "alice-too"]
        )

        with caplog.at_level("WARNING"):
            await _core(session_factory, bridge_id)._owner_from_platform_account(
                "UALICE", "C1"
            )

        assert "2 Switch users" in caplog.text

    async def test_no_inviter_at_all_is_not_a_warning(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        bridge_id, _ = await _bridge_with_account(session_factory, ["alice"])

        with caplog.at_level("WARNING"):
            await _core(session_factory, bridge_id)._owner_from_platform_account(
                None, "C1"
            )

        assert caplog.text == ""


async def _seed_bridge_and_account(
    session: AsyncSession,
    *,
    external_user_id: str = "UALICE",
    username: str = "alice",
) -> tuple[CollaborationBridge, ExternalUser]:
    consumer = Client(
        transport_user_id=f"@ws-{uuid.uuid4().hex[:6]}:test",
        display_name="ws",
        type="collaboration_bridge",
    )
    person = Client(
        transport_user_id=f"@{username}-{uuid.uuid4().hex[:6]}:test",
        display_name=username,
        type="external_user",
    )
    session.add_all([consumer, person])
    await session.flush()
    bridge = CollaborationBridge(
        type="slack", display_name="Slack", client_id=consumer.id, status="active"
    )
    session.add(bridge)
    await session.flush()
    account = ExternalUser(
        bridge_id=bridge.id,
        external_user_id=external_user_id,
        external_username=username,
        client_id=person.id,
    )
    session.add(account)
    await session.flush()
    return bridge, account


def _bridged_room(
    bridge_id: str,
    *,
    created_by_external_user_id: str | None,
    owner_id: str | None = None,
) -> Room:
    return Room(
        transport_room_id=f"!bridged-{uuid.uuid4().hex[:8]}:test",
        name=f"Slack: ch-{uuid.uuid4().hex[:4]}",
        description="Auto-bridged from Slack",
        bridge_id=bridge_id,
        external_channel_id=f"C{uuid.uuid4().hex[:8]}",
        channel_type="channel_public",
        owner_id=owner_id,
        created_by_external_user_id=created_by_external_user_id,
        read_visibility="public",
        write_visibility="private",
    )


async def _confirm_link(
    session: AsyncSession, account: ExternalUser, user_id: str
) -> None:
    request = ExternalUserLinkRequest(
        tenant_id=account.tenant_id,
        external_user_id=account.id,
        user_id=user_id,
        code_hash=f"hash-{uuid.uuid4().hex}",
        code_expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    session.add(request)
    await session.flush()
    await ExternalUserStore().confirm_link_request(session, request)


class TestOwnershipBackfillOnLink:
    async def test_confirming_a_link_assigns_ownerless_rooms_bridged_by_that_account(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            bridge, account = await _seed_bridge_and_account(session)
            other_bridge, _ = await _seed_bridge_and_account(session)
            alice = await _user(session, "alice", bridge.tenant_id, member=True)
            bob = await _user(session, "bob", bridge.tenant_id, member=True)

            mine = _bridged_room(bridge.id, created_by_external_user_id="UALICE")
            already_owned = _bridged_room(
                bridge.id, created_by_external_user_id="UALICE", owner_id=bob
            )
            someone_elses = _bridged_room(bridge.id, created_by_external_user_id="UBOB")
            different_bridge = _bridged_room(
                other_bridge.id, created_by_external_user_id="UALICE"
            )
            session.add_all([mine, already_owned, someone_elses, different_bridge])
            await session.flush()

            await _confirm_link(session, account, alice)
            await session.commit()

            assert (
                await session.scalar(select(Room.owner_id).where(Room.id == mine.id))
            ) == alice
            assert (
                await session.scalar(
                    select(Room.owner_id).where(Room.id == already_owned.id)
                )
            ) == bob
            assert (
                await session.scalar(
                    select(Room.owner_id).where(Room.id == someone_elses.id)
                )
            ) is None
            assert (
                await session.scalar(
                    select(Room.owner_id).where(Room.id == different_bridge.id)
                )
            ) is None
            event = await session.scalar(
                select(AuditEvent).where(AuditEvent.target_id == mine.id)
            )
            assert event is not None
            assert event.action == "ownership.transferred"
            assert event.actor_user_id == alice
            assert event.details == {
                "from": None,
                "to": alice,
                "reason": "external_user_linked",
                "agent_key_reissued": False,
            }

    async def test_shared_external_account_does_not_auto_assign_ownership(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            bridge, account = await _seed_bridge_and_account(session)
            alice = await _user(session, "alice", bridge.tenant_id, member=True)
            bob = await _user(session, "bob", bridge.tenant_id, member=True)
            # Alice already has a verified claim; room was bridged while shared.
            session.add(
                ExternalUserClaim(
                    tenant_id=bridge.tenant_id,
                    external_user_id=account.id,
                    user_id=alice,
                    verified_at=datetime.now(UTC),
                )
            )
            room = _bridged_room(bridge.id, created_by_external_user_id="UALICE")
            session.add(room)
            await session.flush()

            await _confirm_link(session, account, bob)
            await session.commit()

            assert (
                await session.scalar(select(Room.owner_id).where(Room.id == room.id))
            ) is None

    async def test_carry_claims_assigns_ownerless_rooms_on_the_target_bridge(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            old_bridge, old_account = await _seed_bridge_and_account(session)
            new_bridge, new_account = await _seed_bridge_and_account(session)
            alice = await _user(session, "alice", old_bridge.tenant_id, member=True)
            session.add(
                ExternalUserClaim(
                    tenant_id=old_bridge.tenant_id,
                    external_user_id=old_account.id,
                    user_id=alice,
                    verified_at=datetime.now(UTC),
                )
            )
            room = _bridged_room(new_bridge.id, created_by_external_user_id="UALICE")
            session.add(room)
            await session.flush()

            await ExternalUserStore().carry_claims(
                session,
                from_external_user_id=old_account.id,
                to_external_user_id=new_account.id,
            )
            await session.commit()

            assert (
                await session.scalar(select(Room.owner_id).where(Room.id == room.id))
            ) == alice

    async def test_erasing_an_external_user_clears_created_by_external_user_id(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            bridge, account = await _seed_bridge_and_account(session)
            room = _bridged_room(bridge.id, created_by_external_user_id="UALICE")
            session.add(room)
            await session.commit()

            await ErasureStore().delete_identity(session, account.id)
            await session.commit()

            assert (
                await session.scalar(
                    select(Room.created_by_external_user_id).where(Room.id == room.id)
                )
            ) is None

    async def test_create_room_for_channel_records_the_external_user_who_added_switch(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        bridge_id, _ = await _bridge_with_account(session_factory, [])
        core = _core(session_factory, bridge_id)
        core._provisioning_channels = set()
        core._bridge_display_name = "Slack"
        core._inbound_limits = SimpleNamespace(auto_rooms_max=None)  # type: ignore[assignment]
        core._adopt_existing_room = AsyncMock(return_value=None)  # type: ignore[method-assign]
        core._resolve_agents_for_channel = AsyncMock(return_value=[])  # type: ignore[method-assign]
        core._adapter = SimpleNamespace(invite_may_follow_the_add=lambda: False)  # type: ignore[assignment]
        core.add_room_mapping = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
        core._post_first_notice = AsyncMock()  # type: ignore[method-assign]
        core._sync_members_soon = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
        created_room = SimpleNamespace(
            id="room-1",
            transport_room_id="!room-1:test",
            tenant_id=TENANT_ZERO_ID,
        )
        create_room = AsyncMock(return_value=SimpleNamespace(room=created_room))
        core._room_service = SimpleNamespace(  # type: ignore[assignment]
            room_for_channel_elsewhere=AsyncMock(return_value=None),
            create_room=create_room,
        )

        result = await core._create_room_for_channel(
            channel_id="CSALES",
            channel_type="channel_public",
            channel_name="sales",
            added_by_external_user_id="UALICE",
        )

        assert result == ("room-1", "!room-1:test")
        config = create_room.await_args.args[0]
        assert config.owner_id is None
        assert config.created_by_external_user_id == "UALICE"
