"""What the bridge does when a platform takes something back: a post deleted
or edited, a channel deleted or archived. Against real Postgres, so the rows
that go are the rows that were there."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.adapter import PlatformRefused
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import (
    InboundChannelRemoved,
    InboundMessageDeleted,
    InboundMessageEdited,
)
from switch_core.bridges.collaboration.teams.adapter import TeamsAdapter
from switch_core.bridges.collaboration.teams.connector import (
    BotConnectorNotInConversation,
)
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.db.models import (
    BridgeMessageMap,
    ChannelConnectionNotice,
    Client,
    CollaborationBridge,
    ExternalUser,
    Message,
    Room,
)
from switch_core.db.stores.bridge_message_map_store import BridgeMessageMapStore
from switch_core.db.stores.channel_connection_notice_store import (
    ChannelConnectionNoticeStore,
)
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.delivery.send_limits import SendLimits
from switch_core.retention.platform_deletes import PlatformDeletions
from switch_core.transport import InboundMessage as TransportMessage
from switch_core.transport import RoomRef
from switch_core.transport.content import EDITED_AT_KEY
from switch_core.trust.client import NullTrustClient, TrustCheckResult

CHANNEL = "C-takeback"


class _Adapter:
    platform_name = "Slack"
    private_notice_delivery = "in_channel"

    def __init__(self) -> None:
        self.notices: list[tuple[str, str]] = []

    def translate_inbound(self, raw: str) -> str:
        return raw.replace("<@U1>", "@alice")

    @classmethod
    def unlinkable_account_reason(cls, external_user_id: str) -> str | None:
        return None

    async def answer_thread(self, channel_id: str, root_ref: str) -> str | None:
        return root_ref

    async def admin_message(
        self, channel_id: str, body: str, thread_root_id: str | None, **_: Any
    ) -> None:
        self.notices.append((channel_id, body))


class _GoneRefusal(Exception):
    """What the adapter below reads as a post refused for a channel gone."""


class _GoneAdapter(_Adapter):
    def __init__(self, *, still_gone: bool = True) -> None:
        super().__init__()
        self.still_gone = still_gone
        self.asked: list[str] = []

    @classmethod
    def refused_as_gone(cls, exc: BaseException) -> bool:
        return isinstance(exc, _GoneRefusal)

    async def confirm_gone(self, channel_id: str, exc: BaseException) -> bool:
        self.asked.append(channel_id)
        return self.still_gone


class _CertainAdapter(_GoneAdapter):
    """Its refusal can only mean gone, as Slack's `is_archived`."""

    @classmethod
    def gone_for_certain(cls, exc: BaseException) -> bool:
        return isinstance(exc, _GoneRefusal)


class _TeamsLikeAdapter(_GoneAdapter):
    platform_name = "Microsoft Teams"

    @classmethod
    def refused_as_gone(cls, exc: BaseException) -> bool:
        return TeamsAdapter.refused_as_gone(exc)


class _RefusingRelay:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    async def __call__(self, channel_id: str, event: TransportMessage) -> None:
        self.calls += 1
        raise self.error


def _refusing_relay(core: CollaborationCore, error: Exception) -> _RefusingRelay:
    """`core` relaying an agent's message to CHANNEL, the platform refusing
    it with `error`."""
    relay = _RefusingRelay(error)
    if not isinstance(core._adapter, _GoneAdapter):
        core._adapter = _GoneAdapter()  # type: ignore[assignment]
    core._bridge_type = "slack"
    # Keep a bridge `_setup` made: its id finds the channel's connection notice.
    core._bridge_id = getattr(core, "_bridge_id", "bridge-1")
    core._bridge_display_name = "Test workspace"
    core._workspace_consumer_transport_user_id = "@bridge:test"
    core._relay_outbound_message = relay  # type: ignore[method-assign]

    async def _not_human(sender: str) -> bool:
        return False

    async def _channel(room_id: str) -> str:
        return CHANNEL

    core._is_human_sender = _not_human  # type: ignore[method-assign]
    core._channel_for_room = _channel  # type: ignore[method-assign]
    return relay


def _agent_message(room: Room) -> TransportMessage:
    return TransportMessage(
        room_id=room.transport_room_id,
        sender="@agent:test",
        event_id="$new",
        timestamp=0,
        body="hello",
    )


class _Person:
    """A human actor, as far as its sends are admitted."""

    def __init__(self, client_id: str, limits: SendLimits) -> None:
        self._client_id = client_id
        self._limits = limits
        self.edit_refusal_told = False

    def admit_message(self, authored: str | None, room_id: str) -> None:
        self._limits.admit(self._client_id, authored, actor="human")


class _Admin(SystemActor):
    """The workspace's admin client, as far as the notices it posts."""

    def __init__(self) -> None:
        self.notices: list[tuple[str, str, AdminMessageType]] = []

    async def send_admin(  # type: ignore[override]
        self, room_id: str, body: str, *, message_type: AdminMessageType, **_: Any
    ) -> str | None:
        self.notices.append((room_id, body, message_type))
        return "$notice"


class _People:
    """The running human actors, each held to `limits`, and the admin client."""

    def __init__(self, limits: SendLimits) -> None:
        self.limits = limits
        self._running: dict[str, _Person] = {}
        self.admin = _Admin()

    def get_by_type(self, client_type: str, tenant_id: str) -> list[Any]:
        return [self.admin] if client_type == "admin" else []

    def get(self, client_id: str) -> _Person:
        if client_id not in self._running:
            self._running[client_id] = _Person(client_id, self.limits)
        return self._running[client_id]


def _limits(*, burst: int = 30, max_chars: int = 1000) -> SendLimits:
    return SendLimits(
        max_message_chars=max_chars, burst=burst, per_second=0.001, clock=lambda: 0.0
    )


class _RoomService:
    def __init__(self) -> None:
        self.unlinked: list[str] = []
        self.changed: list[tuple[str, str]] = []

    async def unlink_bridge_from_room(self, room_id: str) -> None:
        self.unlinked.append(room_id)

    def room_changed(self, tenant_id: str, room_id: str) -> None:
        self.changed.append((tenant_id, room_id))


class _Blocking:
    async def check(
        self,
        *,
        tenant_id: str,
        role: str,
        content: str,
        room_id: str,
        agent: object = None,
    ) -> Any:
        return TrustCheckResult(outcome="blocked", policy_id="p", policy_name="P")

    async def is_active(self, tenant_id: str) -> bool:
        return True


class _Recording:
    def __init__(self) -> None:
        self.checked: list[tuple[str, str]] = []

    async def check(
        self,
        *,
        tenant_id: str,
        role: str,
        content: str,
        room_id: str,
        agent: object = None,
    ) -> Any:
        self.checked.append((role, content))
        return TrustCheckResult(outcome="ok", policy_id=None, policy_name=None)

    async def is_active(self, tenant_id: str) -> bool:
        return True


async def _setup(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[CollaborationCore, Room, str]:
    """A bridge holding a room for CHANNEL, with a person's post `p-person`,
    an agent's reply the bridge posted as `p-agent`, and a message written in
    Switch that never reached the platform."""
    async with session_factory() as session:
        bridge_client = Client(
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="bridge",
            type="bridge",
        )
        person = Client(
            transport_user_id=f"@person-{uuid.uuid4().hex[:8]}:test",
            display_name="alice",
            type="user",
        )
        session.add_all([bridge_client, person])
        await session.flush()
        bridge = CollaborationBridge(
            type="slack",
            display_name="Slack",
            client_id=bridge_client.id,
            status="active",
        )
        session.add(bridge)
        await session.flush()
        session.add(
            ExternalUser(
                bridge_id=bridge.id,
                external_user_id="U1",
                external_username="alice",
                client_id=person.id,
            )
        )
        room = Room(
            transport_room_id=f"!takeback-{uuid.uuid4().hex[:8]}:test",
            name="takeback",
            description="takeback",
            bridge_id=bridge.id,
            external_channel_id=CHANNEL,
        )
        session.add(room)
        await session.flush()
        for event_id, sender in (
            ("$person", person.transport_user_id),
            ("$agent", "@agent:test"),
            ("$switch-only", "@agent:test"),
        ):
            await MessageStore().create(
                session,
                Message(
                    room_id=room.id,
                    transport_event_id=event_id,
                    sender_id=sender,
                    event_type="m.room.message",
                    msgtype="m.text",
                    body=event_id,
                    content={"msgtype": "m.text", "body": event_id},
                ),
                [],
            )
        for event_id, post in (("$person", "p-person"), ("$agent", "p-agent")):
            session.add(
                BridgeMessageMap(
                    bridge_id=bridge.id,
                    external_channel_id=CHANNEL,
                    transport_event_id=event_id,
                    external_post_id=post,
                )
            )
        await session.commit()

    core = CollaborationCore.__new__(CollaborationCore)
    core._bridge_id = bridge.id
    core._bridge_tenant_id = room.tenant_id
    core._room_tenants = {room.id: room.tenant_id}
    core._channel_to_room = {CHANNEL: (room.id, room.transport_room_id)}
    core._channel_locks = {}
    core._session_factory = session_factory
    core._platform_deletions = PlatformDeletions()
    core._adapter = _Adapter()  # type: ignore[assignment]
    core._trust_client = NullTrustClient()
    core._room_service = _RoomService()  # type: ignore[assignment]
    core._external_user_store = ExternalUserStore()
    core._room_store = RoomStore()
    core._client_lifecycle = _People(_limits())  # type: ignore[assignment]
    core._channel_connection_notice_store = ChannelConnectionNoticeStore()
    core._bridge_message_map_store = BridgeMessageMapStore()
    return core, room, person.transport_user_id


async def _told_connected(
    session_factory: async_sessionmaker[AsyncSession],
    room: Room,
    *,
    predates_notice: bool,
) -> None:
    """Record CHANNEL as told it is connected to Switch: the app posted there.
    With `predates_notice`, the row the migration wrote for a channel bound
    before the notice existed, which was never told."""
    assert room.bridge_id is not None
    async with session_factory() as session:
        session.add(
            ChannelConnectionNotice(
                tenant_id=room.tenant_id,
                bridge_id=room.bridge_id,
                external_channel_id=CHANNEL,
                predates_notice=predates_notice,
            )
        )
        await session.commit()


def _notices(core: CollaborationCore) -> list[tuple[str, str, AdminMessageType]]:
    people: Any = core._client_lifecycle
    return people.admin.notices


async def _bodies(session_factory: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    async with session_factory() as session:
        rows = (await session.execute(select(Message))).scalars().all()
    return {row.transport_event_id: row.body or "" for row in rows}


class TestDeleted:
    async def test_a_persons_post_deleted_there_is_deleted_here(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, _, _ = await _setup(session_factory)

        await core._handle_message_deleted(
            InboundMessageDeleted(channel_id=CHANNEL, message_ref="p-person")
        )

        assert set(await _bodies(session_factory)) == {"$agent", "$switch-only"}

    async def test_a_post_carrying_a_message_written_in_switch_is_left_alone(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, _, _ = await _setup(session_factory)

        await core._handle_message_deleted(
            InboundMessageDeleted(channel_id=CHANNEL, message_ref="p-agent")
        )
        await core._handle_message_deleted(
            InboundMessageDeleted(channel_id=CHANNEL, message_ref="p-unknown")
        )
        await core._handle_message_deleted(
            InboundMessageDeleted(channel_id="C-unbridged", message_ref="p-person")
        )

        assert set(await _bodies(session_factory)) == {
            "$person",
            "$agent",
            "$switch-only",
        }


class TestEdited:
    async def test_the_copy_says_the_new_words_in_place(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, _, _ = await _setup(session_factory)
        async with session_factory() as session:
            before = await MessageStore().get_by_transport_event_id(session, "$person")
        assert before is not None

        await core._handle_message_edited(
            InboundMessageEdited(
                channel_id=CHANNEL, message_ref="p-person", content="hi <@U1>"
            )
        )

        async with session_factory() as session:
            after = await MessageStore().get_by_transport_event_id(session, "$person")
            mapping = (
                await session.execute(
                    select(BridgeMessageMap).where(
                        BridgeMessageMap.transport_event_id == "$person"
                    )
                )
            ).scalar_one_or_none()
        assert after is not None
        assert after.body == "hi @alice"
        assert after.seq == before.seq
        assert EDITED_AT_KEY in after.content
        assert mapping is not None

    async def test_an_edit_of_a_post_not_written_there_never_reaches_trust(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, _, _ = await _setup(session_factory)
        trust = _Recording()
        core._trust_client = trust  # type: ignore[assignment]

        await core._handle_message_edited(
            InboundMessageEdited(
                channel_id=CHANNEL, message_ref="p-agent", content="streamed"
            )
        )
        await core._handle_message_edited(
            InboundMessageEdited(
                channel_id=CHANNEL, message_ref="p-unknown", content="streamed"
            )
        )

        assert trust.checked == []
        assert await _bodies(session_factory) == {
            "$person": "$person",
            "$agent": "$agent",
            "$switch-only": "$switch-only",
        }

    async def test_a_persons_edit_passes_trust_as_a_user_message(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, _, _ = await _setup(session_factory)
        trust = _Recording()
        core._trust_client = trust  # type: ignore[assignment]

        await core._handle_message_edited(
            InboundMessageEdited(
                channel_id=CHANNEL, message_ref="p-person", content="hi <@U1>"
            )
        )

        assert trust.checked == [("user", "hi @alice")]
        assert (await _bodies(session_factory))["$person"] == "hi @alice"

    async def test_words_switch_trust_refuses_delete_the_message(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, _, _ = await _setup(session_factory)
        core._trust_client = _Blocking()  # type: ignore[assignment]

        await core._handle_message_edited(
            InboundMessageEdited(
                channel_id=CHANNEL, message_ref="p-person", content="secret"
            )
        )

        assert set(await _bodies(session_factory)) == {"$agent", "$switch-only"}


class TestAnEditIsAdmitted:
    async def test_an_edit_past_the_allowance_leaves_the_message_and_is_told_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, _, _ = await _setup(session_factory)
        core._client_lifecycle = _People(_limits(burst=1))  # type: ignore[assignment]
        trust = _Recording()
        core._trust_client = trust  # type: ignore[assignment]

        for words in ("first", "second", "third"):
            await core._handle_message_edited(
                InboundMessageEdited(
                    channel_id=CHANNEL, message_ref="p-person", content=words
                )
            )

        assert (await _bodies(session_factory))["$person"] == "first"
        assert trust.checked == [("user", "first")]
        adapter: Any = core._adapter
        assert len(adapter.notices) == 1
        channel, notice = adapter.notices[0]
        assert channel == CHANNEL
        assert "Your edit was not applied" in notice
        assert "faster than Switch accepts" in notice

    async def test_an_edit_over_the_length_limit_leaves_the_message(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, _, _ = await _setup(session_factory)
        core._client_lifecycle = _People(_limits(max_chars=5))  # type: ignore[assignment]
        trust = _Recording()
        core._trust_client = trust  # type: ignore[assignment]

        await core._handle_message_edited(
            InboundMessageEdited(
                channel_id=CHANNEL, message_ref="p-person", content="far too long"
            )
        )

        assert (await _bodies(session_factory))["$person"] == "$person"
        assert trust.checked == []
        adapter: Any = core._adapter
        [(_, notice)] = adapter.notices
        assert "at most 5" in notice


class TestChannelRemoved:
    async def test_a_deleted_channel_takes_every_message_and_the_link(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, room, _ = await _setup(session_factory)

        await core._handle_channel_removed(
            InboundChannelRemoved(channel_id=CHANNEL, deleted=True)
        )

        service: Any = core._room_service
        assert await _bodies(session_factory) == {}
        assert service.unlinked == [room.id]
        assert service.changed == [(room.tenant_id, room.id)]

    async def test_an_archived_channel_takes_only_the_link(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, room, _ = await _setup(session_factory)

        await core._handle_channel_removed(
            InboundChannelRemoved(channel_id=CHANNEL, deleted=False)
        )

        service: Any = core._room_service
        assert len(await _bodies(session_factory)) == 3
        assert service.unlinked == [room.id]

    async def test_a_post_refused_as_gone_unlinks_the_room_and_tells_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The platform sent no event for it (missed, or the app was removed
        from the channel): the first refused post does what the event would
        have done, and does not fail the message."""
        core, room, _ = await _setup(session_factory)
        await _told_connected(session_factory, room, predates_notice=False)
        relay = _refusing_relay(core, _GoneRefusal())

        await core.handle_outbound_message(
            RoomRef(room_id=room.transport_room_id), _agent_message(room)
        )

        service: Any = core._room_service
        adapter: Any = core._adapter
        assert relay.calls == 1
        assert adapter.asked == [CHANNEL]
        assert service.unlinked == [room.id]
        assert len(await _bodies(session_factory)) == 3
        [(notified, body, kind)] = _notices(core)
        assert notified == room.transport_room_id
        assert "no longer linked to its Slack channel" in body
        assert kind == AdminMessageType.ROOM_SETTINGS_NOTICE

    async def test_a_channel_not_gone_when_asked_again_keeps_its_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, room, _ = await _setup(session_factory)
        await _told_connected(session_factory, room, predates_notice=False)
        core._adapter = _GoneAdapter(still_gone=False)  # type: ignore[assignment]
        _refusing_relay(core, _GoneRefusal())

        with pytest.raises(_GoneRefusal):
            await core.handle_outbound_message(
                RoomRef(room_id=room.transport_room_id), _agent_message(room)
            )

        service: Any = core._room_service
        assert service.unlinked == []
        assert _notices(core) == []

    async def test_a_channel_the_app_never_posted_in_keeps_its_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A private channel nobody has added the app to yet is refused the
        same way, and is waiting to be set up, not gone."""
        core, room, _ = await _setup(session_factory)
        _refusing_relay(core, _GoneRefusal())

        with pytest.raises(_GoneRefusal):
            await core.handle_outbound_message(
                RoomRef(room_id=room.transport_room_id), _agent_message(room)
            )

        service: Any = core._room_service
        adapter: Any = core._adapter
        assert service.unlinked == []
        assert adapter.asked == []

    async def test_a_channel_bound_before_the_notice_existed_keeps_its_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Its row says it was never told, so it is no sign the app posted
        there: a private channel the app was never added to stays linked."""
        core, room, _ = await _setup(session_factory)
        await _told_connected(session_factory, room, predates_notice=True)
        _refusing_relay(core, _GoneRefusal())

        with pytest.raises(_GoneRefusal):
            await core.handle_outbound_message(
                RoomRef(room_id=room.transport_room_id), _agent_message(room)
            )

        service: Any = core._room_service
        adapter: Any = core._adapter
        assert service.unlinked == []
        assert adapter.asked == []

    async def test_a_channel_gone_for_certain_is_unlinked_without_being_told(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A direct room or a chat opened from Switch is never told it was
        connected. Archived in the platform, it is still unlinked, instead of
        failing every message after."""
        core, room, _ = await _setup(session_factory)
        core._adapter = _CertainAdapter()  # type: ignore[assignment]
        relay = _refusing_relay(core, _GoneRefusal())

        await core.handle_outbound_message(
            RoomRef(room_id=room.transport_room_id), _agent_message(room)
        )

        service: Any = core._room_service
        assert relay.calls == 1
        assert service.unlinked == [room.id]
        [(_, body, _)] = _notices(core)
        assert "no longer linked to its Slack channel" in body

    async def test_a_teams_post_refused_as_not_in_the_roster_unlinks_the_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Teams' refusal reaches the bridge as `PlatformRefused`, which is
        otherwise told in the room as a message that did not arrive."""
        core, room, _ = await _setup(session_factory)
        await _told_connected(session_factory, room, predates_notice=False)
        core._adapter = _TeamsLikeAdapter()  # type: ignore[assignment]
        core._bridge_type = "teams"
        roster = BotConnectorNotInConversation(
            "send failed (403)",
            status=403,
            retry_after=None,
            code="BotNotInConversationRoster",
        )
        refused = PlatformRefused(
            str(roster),
            reason="the app isn't in this channel.",
            channel_reachable=False,
        )
        refused.__cause__ = roster

        await core._settle_refused(
            CHANNEL, _agent_message(room), "$new", "agent", None, refused
        )

        service: Any = core._room_service
        assert service.unlinked == [room.id]
        [(_, body, _)] = _notices(core)
        assert "Microsoft Teams says the channel is gone" in body

    async def test_any_other_refusal_still_fails_the_message(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, room, _ = await _setup(session_factory)
        _refusing_relay(core, RuntimeError("Slack is down"))

        with pytest.raises(RuntimeError):
            await core.handle_outbound_message(
                RoomRef(room_id=room.transport_room_id), _agent_message(room)
            )

        service: Any = core._room_service
        assert service.unlinked == []

    async def test_a_channel_deleted_while_its_room_is_being_made_loses_the_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        core, room, _ = await _setup(session_factory)
        mapping = core._channel_to_room.pop(CHANNEL)
        lock = core._channel_locks.setdefault(CHANNEL, asyncio.Lock())

        async with lock:
            removal = asyncio.create_task(
                core._handle_channel_removed(
                    InboundChannelRemoved(channel_id=CHANNEL, deleted=True)
                )
            )
            await asyncio.sleep(0)
            core._channel_to_room[CHANNEL] = mapping
        await removal

        service: Any = core._room_service
        assert await _bodies(session_factory) == {}
        assert service.unlinked == [room.id]


def test_the_handlers_are_installed_before_the_adapter_starts() -> None:
    """The halves are tested apart from each other, so without this the lines
    in `start` that connect them could be deleted and every other test would
    still pass, while the adapter reported into handlers that are None."""
    installed: dict[str, Any] = {}
    started: list[str] = []

    class _StartAdapter:
        def set_channel_type_handler(self, handler: Any) -> None: ...
        def set_channel_rename_handler(self, handler: Any) -> None: ...
        def set_interaction_handler(self, handler: Any) -> None: ...
        def set_secret_answer_handler(self, handler: Any) -> None: ...
        def set_user_left_handler(self, handler: Any) -> None: ...
        def set_member_sync_hooks(self, **hooks: Any) -> None: ...
        def set_activity_resolver(self, resolver: Any) -> None: ...
        def set_on_attached(self, callback: Any) -> None: ...

        def set_channel_migration_handler(self, handler: Any) -> None:
            installed["on_channel_migrated"] = handler

        def set_agent_presentation_resolver(self, resolver: Any) -> None:
            installed["agent_presentation"] = resolver

        def set_takeback_handlers(self, **handlers: Any) -> None:
            installed.update(handlers)

        def set_reaction_handler(self, handler: Any) -> None:
            installed["on_reaction"] = handler

        def set_post_refused_handler(self, handler: Any) -> None:
            installed["on_post_refused"] = handler

        def set_join_request_handler(self, handler: Any) -> None:
            installed["on_join_request"] = handler

        def set_channel_notice_handler(self, handler: Any) -> None:
            installed["on_channel_notice"] = handler

        async def start(self, **kwargs: Any) -> None:
            started.append("started")
            assert set(installed) == {
                "on_channel_migrated",
                "agent_presentation",
                "on_message_deleted",
                "on_message_edited",
                "on_channel_removed",
                "on_reaction",
                "on_post_refused",
                "on_join_request",
                "on_channel_notice",
            }

    core = CollaborationCore.__new__(CollaborationCore)
    core._adapter = _StartAdapter()  # type: ignore[assignment]
    core._active = False
    core._identity_task = None

    async def _noop() -> None:
        return None

    core._load_channel_map = _noop  # type: ignore[method-assign]
    core._load_existing_human_actors = _noop  # type: ignore[method-assign]
    core._provision_identities_on_attach = lambda: None  # type: ignore[method-assign]
    asyncio.run(CollaborationCore.start(core))

    assert started == ["started"]
    assert installed["on_channel_migrated"] == core._handle_channel_migrated
    assert installed["agent_presentation"] == core._agent_presentation
    assert installed["on_channel_notice"] == core._handle_channel_notice
    assert set(installed) == {
        "on_channel_migrated",
        "agent_presentation",
        "on_message_deleted",
        "on_message_edited",
        "on_channel_removed",
        "on_reaction",
        "on_post_refused",
        "on_join_request",
        "on_channel_notice",
    }
