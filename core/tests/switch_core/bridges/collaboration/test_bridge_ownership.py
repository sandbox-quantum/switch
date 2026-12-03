"""One process listens for a collaboration bridge; every other runs it quietly.

Against real PostgreSQL, two "processes" on one database, each wired the way
`main` wires one for bridges: its own message listener and signal bus, process
lease, ownership and cursor writer, client lifecycle, room service and bridge
lifecycle. Both run the bridge. The platform here (`_Platform`) is the one
messaging service both copies talk to: it knows which copies listen to it and
records what is posted to it, so a test can say that a reply reached the
channel once and that only one process holds the connection.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from switch_core.bridges.agent.protocol.agent_connections import AgentConnectionRegistry
from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.bridge_signals import BridgeSignals
from switch_core.bridges.collaboration.collaboration_core import (
    CONNECTION_NOTICE,
    CollaborationCore,
)
from switch_core.bridges.collaboration.inbound_limits import DEFAULT_INBOUND_LIMITS
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.models import (
    BridgeConnectionConfig,
    ChannelType,
    InboundAgentJoin,
    InboundAppJoin,
    InboundCommand,
    InboundMessage,
    InboundUserJoin,
)
from switch_core.bridges.resource.service import ResourceService
from switch_core.clients.actor import Actor, HumanActor
from switch_core.clients.client_factory import ClientFactory
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.db.models import (
    TENANT_ZERO_ID,
    BridgeMessageMap,
    Client,
    CollaborationBridge,
    ExternalUser,
    Message,
    Room,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.bridge_message_map_store import BridgeMessageMapStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.delivery_cursor_store import DeliveryCursorStore
from switch_core.db.stores.document_store import DocumentStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.media_store import MediaStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.ownership_lease_store import OwnershipLeaseStore
from switch_core.db.stores.package_store import PackageStore
from switch_core.db.stores.reference_store import ReferenceStore
from switch_core.db.stores.reference_type_store import ReferenceTypeStore
from switch_core.db.stores.room_link_store import RoomLinkStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.switch_core_process_store import SwitchCoreProcessStore
from switch_core.db.stores.tenant_store import TenantStore
from switch_core.db.stores.usage_store import UsageStore
from switch_core.keys import Keyring
from switch_core.messages.notify import MessageListener
from switch_core.ownership import Ownership
from switch_core.process_lease import ProcessLease
from switch_core.provisioning.postgres import PostgresProvisioning
from switch_core.room_service import RoomCreateConfig, RoomService
from switch_core.signals import SignalBus
from switch_core.tenant_context import tenant_scope
from switch_core.transport.cursors import CursorWriter
from switch_core.transport.ephemeral import EphemeralBus
from switch_core.transport.invites import InviteBus
from switch_core.transport.membership_signals import MembershipSignals
from switch_core.transport.observer import IgnoreParticipantMessages
from switch_core.transport.room_cache import RoomCacheLimits, RoomDeliveryCache
from tests.ownership import process_lease_on
from tests.routing import router_on

TIMEOUT = 10.0
CHAT = "fakechat"
LOUD_CHAT = "loudchat"
READING_CHAT = "readingchat"
CHANNEL = "C1"


class _Platform:
    """The messaging service every copy of the bridge talks to."""

    def __init__(self) -> None:
        self.listening: list[_Chat] = []
        self.posts: list[tuple[str, str, str]] = []
        # Channels told they are connected to Switch, kept apart from `posts`
        # because these tests are about what is relayed.
        self.connection_notices: list[str] = []
        # Everything said in the channel, and when, as a history call reads it.
        self.history: list[tuple[datetime, InboundMessage]] = []
        # Which copy of the bridge read back, and from when, once it was done.
        self.read_backs: list[tuple[_Chat, datetime]] = []
        # Whether a connection that opens is live at once; when not, its
        # events reach it once a test says so.
        self.live = True
        # A shared connection the bridge joins already up, listening before its
        # adapter has started.
        self.up_before_start = False
        # When set, a read-back waits for it before it reads, and says so.
        self.read_back_gate: asyncio.Event | None = None
        self.reading_back = asyncio.Event()
        # When set, an adapter that has opened its connection waits for it
        # before its start returns, as Discord's does while it syncs commands.
        self.start_gate: asyncio.Event | None = None

    async def say(self, *, user_id: str, text: str, ref: str) -> None:
        """Someone writes in the channel. Every open connection hears it, as
        Mattermost hands every post to every socket. A bridge connects in its
        own task once it is started, so this waits for a connection first."""
        async with asyncio.timeout(TIMEOUT):
            while not self.listening:
                await asyncio.sleep(0.01)
        post = _post(user_id=user_id, text=text, ref=ref)
        self.history.append((datetime.now(UTC), post))
        for chat in list(self.listening):
            await chat.hear(post)

    def say_unheard(self, *, user_id: str, text: str, ref: str) -> None:
        """Someone writes in the channel while no connection is open."""
        assert not self.listening
        self.history.append(
            (datetime.now(UTC), _post(user_id=user_id, text=text, ref=ref))
        )

    def say_undelivered(self, *, user_id: str, text: str, ref: str) -> None:
        """Someone writes in the channel while a connection that just opened
        is not yet delivered to, as Slack's Socket Mode is for about a second."""
        self.history.append(
            (datetime.now(UTC), _post(user_id=user_id, text=text, ref=ref))
        )

    async def command(self, *, user_id: str, command: str, ref: str) -> None:
        """Someone types a command in the channel, heard like a post."""
        async with asyncio.timeout(TIMEOUT):
            while not self.listening:
                await asyncio.sleep(0.01)
        for chat in list(self.listening):
            await chat.hear_command(
                InboundCommand(
                    channel_id=CHANNEL,
                    channel_type="channel_public",
                    sender_id=user_id,
                    sender_name=user_id.lower(),
                    command=command,
                    args="",
                    message_ref=ref,
                )
            )

    def posted(self) -> list[str]:
        return [text for _, _, text in self.posts]


def _post(*, user_id: str, text: str, ref: str) -> InboundMessage:
    return InboundMessage(
        channel_id=CHANNEL,
        channel_type="channel_public",
        sender_id=user_id,
        sender_name=user_id.lower(),
        content=text,
        message_ref=ref,
    )


class _ChatConfig(BridgeConnectionConfig):
    token: str


class _Chat(PlatformAdapter):
    """A platform that listens over a connection of its own, like Slack's
    Socket Mode or Mattermost's websocket, and keeps quiet when told to."""

    display_name: ClassVar[str] = "Fake Chat"
    supports_channel_creation: ClassVar[bool] = False
    supports_directory_search: ClassVar[bool] = False
    keeps_quiet_unless_listening: ClassVar[bool] = True
    platform: ClassVar[_Platform]

    def __init__(self, *, config: _ChatConfig) -> None:
        super().__init__()
        self.config = config

    async def start(
        self,
        on_message: Callable[[InboundMessage], Awaitable[None]],
        on_command: Callable[[InboundCommand], Awaitable[None]],
        on_agent_joined: Callable[[InboundAgentJoin], Awaitable[None]],
        on_user_joined: Callable[[InboundUserJoin], Awaitable[None]],
        on_app_joined: Callable[[InboundAppJoin], Awaitable[None]],
    ) -> None:
        self._on_message = on_message
        self._on_command = on_command
        if self._listening or not self.keeps_quiet_unless_listening:
            self.platform.listening.append(self)

    async def stop(self) -> None:
        if self in self.platform.listening:
            self.platform.listening.remove(self)

    async def hear(self, message: InboundMessage) -> None:
        """A delivery from the platform: over the connection where this copy
        listens, or a webhook reaching a quiet one."""
        assert self._on_message is not None
        await self._on_message(message)

    async def hear_command(self, command: InboundCommand) -> None:
        assert self._on_command is not None
        await self._on_command(command)

    async def send_message(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        room_wide_mention: bool = False,
    ) -> str | None:
        if content == CONNECTION_NOTICE:
            self.platform.connection_notices.append(channel_id)
            return f"notice-{len(self.platform.connection_notices)}"
        self.platform.posts.append((channel_id, sender_name, content))
        return f"post-{len(self.platform.posts)}"

    async def update_message(self, *a: Any, **k: Any) -> Any:
        return None

    async def delete_message(self, *a: Any, **k: Any) -> Any:
        return None

    async def send_typing(self, *a: Any, **k: Any) -> Any:
        return None

    async def create_channel(self, *a: Any, **k: Any) -> Any:
        raise NotImplementedError

    async def get_channel_type(self, channel_id: str) -> ChannelType:
        return "channel_public"

    async def add_agents_to_channel(self, *a: Any, **k: Any) -> Any:
        return None

    async def add_users_to_channel(self, *a: Any, **k: Any) -> Any:
        return None

    async def create_agent_identity(self, *a: Any, **k: Any) -> Any:
        return None

    async def remove_agent_identity(self, *a: Any, **k: Any) -> Any:
        return None

    async def get_channel_agent_names(self, *a: Any, **k: Any) -> Any:
        return []

    def _render_outbound(self, content: str) -> str:
        return content

    def translate_inbound(self, raw: Any) -> str:
        return str(raw)


class _ReadingChat(_Chat):
    """A platform that sends nothing again to a connection that was not open,
    as Discord and Mattermost do, whose adapter reads its history back."""

    async def start(
        self,
        on_message: Callable[[InboundMessage], Awaitable[None]],
        on_command: Callable[[InboundCommand], Awaitable[None]],
        on_agent_joined: Callable[[InboundAgentJoin], Awaitable[None]],
        on_user_joined: Callable[[InboundUserJoin], Awaitable[None]],
        on_app_joined: Callable[[InboundAppJoin], Awaitable[None]],
    ) -> None:
        await super().start(
            on_message, on_command, on_agent_joined, on_user_joined, on_app_joined
        )
        if self.platform.start_gate is not None:
            await self.platform.start_gate.wait()

    def listening(self) -> bool:
        if self.platform.up_before_start:
            return self.platform.live
        return self in self.platform.listening and self.platform.live

    async def read_back(self, since: datetime, channel_ids: Collection[str]) -> int:
        self.platform.reading_back.set()
        if self.platform.read_back_gate is not None:
            await self.platform.read_back_gate.wait()
        handed = 0
        for said_at, post in list(self.platform.history):
            if said_at > since and post.channel_id in channel_ids:
                await self.hear(post)
                handed += 1
        self.platform.read_backs.append((self, since))
        return handed


class _LoudChat(_Chat):
    """A platform whose adapter cannot keep quiet: every process's copy
    listens to it."""

    keeps_quiet_unless_listening: ClassVar[bool] = False


class _PublisherThatFailsToStop:
    """A bridge's session-activity publisher whose stop raises. Stands in for
    anything that can go wrong as a bridge stops, before its adapter does.
    It can be swapped in while the bridge is still starting: the adapter
    listens before the bridge starts its publisher, so `start` has to work."""

    def start(self) -> None:
        pass

    async def stop(self) -> None:
        raise RuntimeError("the publisher's task had died")


@dataclass
class _Process:
    lease: ProcessLease
    ownership: Ownership
    bus: SignalBus
    writer: CursorWriter
    listener: MessageListener
    clients: ClientLifecycleService
    bridges: CollaborationBridgeLifecycleService
    tasks: list[asyncio.Task[None]] = field(default_factory=list)
    stopped: bool = False

    async def boot(self) -> None:
        """Start as `main` does: every client, every bridge wanted, the first
        balance starting what this process holds, then the quiet copies."""
        await self.clients.start_all()
        await self.bridges.start_all()
        await self.ownership.start()
        await self.bridges.start_quiet_copies()

    async def settled(self) -> None:
        """Wait out the quiet copies a hand-over starts in the background."""
        async with asyncio.timeout(TIMEOUT):
            while self.bridges._quiet_starts:
                await asyncio.sleep(0.01)

    async def stop(self) -> None:
        """Shut down as `main` does: owned work first, then the rest."""
        if self.stopped:
            return
        self.stopped = True
        await self.ownership.stop()
        await self.bridges.stop_all()
        await self.lease.stop()
        await self.clients.stop_all()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.bus.stop()
        await self.listener.stop()


def _config() -> Any:
    config = MagicMock()
    config.gateway_public_url = "https://gw.example"
    config.messaging_public_url = None
    config.collaboration_callback_host = "127.0.0.1"
    config.collaboration_callback_port = 0
    config.keyring = Keyring.parse("test:" + "x" * 40, legacy_secret=None)
    config.agent_media_max_bytes = 1 << 20
    config.bridge_inbound_files_max = DEFAULT_INBOUND_LIMITS.files_per_message
    config.bridge_inbound_downloads_max = DEFAULT_INBOUND_LIMITS.downloads_at_once
    config.bridge_people_max = None
    config.bridge_auto_rooms_max = None
    config.id_server_name = "test"
    config.outbound_policy.check_url = AsyncMock(return_value=None)
    return config


async def _process(
    postgres_url: str, session_factory: async_sessionmaker[AsyncSession]
) -> _Process:
    def engine() -> Any:
        return create_async_engine(postgres_url, poolclass=NullPool)

    listener = MessageListener(engine)
    await listener.start()
    await asyncio.wait_for(listener.connected.wait(), TIMEOUT)
    lease = process_lease_on(session_factory)
    await lease.renew()
    bus = SignalBus(session_factory, engine, process_id=lease.process_id)
    ownership = Ownership(
        lease=lease,
        session_factory=session_factory,
        bus=bus,
        store=OwnershipLeaseStore(),
        processes=SwitchCoreProcessStore(),
    )
    writer = CursorWriter(
        session_factory=session_factory,
        cursors=DeliveryCursorStore(),
        leases=OwnershipLeaseStore(),
        process_id=lease.process_id,
    )
    invites = InviteBus()
    # This process's own router: the rows it writes are routed here.
    router = router_on(session_factory)
    MembershipSignals(invites=invites, bus=bus, router=router)
    room_cache = RoomDeliveryCache(
        session_factory=session_factory,
        message_store=MessageStore(),
        limits=RoomCacheLimits(
            max_bytes=1 << 24,
            max_rooms=100,
            max_rows_per_room=200,
            max_age_seconds=60.0,
        ),
    )
    factory = ClientFactory(
        client_store=ClientStore(),
        session_factory=session_factory,
        config=MagicMock(extra_rooms_at_once=4),
        room_store=RoomStore(),
        message_store=MessageStore(),
        usage_store=UsageStore(),
        media_store=MediaStore(),
        listener=listener,
        invites=invites,
        ephemeral=EphemeralBus(),
        room_cache=room_cache,
        message_observer=IgnoreParticipantMessages(),
        router=router,
    )
    factory.register("user", HumanActor)
    factory.register("bridge", Actor)
    provisioning = PostgresProvisioning(
        session_factory=session_factory,
        room_store=RoomStore(),
        client_store=ClientStore(),
        router=router,
        invites=invites,
    )
    clients = ClientLifecycleService(
        provisioning=provisioning,
        client_store=ClientStore(),
        tenant_store=TenantStore(),
        client_factory=factory,
        session_factory=session_factory,
        # The server name the bridges read back clients' ids with.
        config=_config(),
        tenants_isolated=True,
        ownership=ownership,
        cursor_writer=writer,
    )
    bridges = CollaborationBridgeLifecycleService(
        bridge_store=CollaborationBridgeStore(),
        external_user_store=ExternalUserStore(),
        bridge_message_map_store=BridgeMessageMapStore(),
        room_store=RoomStore(),
        agent_store=AgentStore(),
        client_store=ClientStore(),
        client_lifecycle=clients,
        room_service=None,  # type: ignore[arg-type]  # set below
        provisioning=provisioning,
        session_factory=session_factory,
        config=_config(),
        client_factory=factory,
        session_activity_listener=MagicMock(),
        session_activity_service=MagicMock(),
        connections=AgentConnectionRegistry(),
        ownership=ownership,
        cursor_writer=writer,
    )
    bridges.register_adapter(CHAT, _Chat, _ChatConfig)
    bridges.register_adapter(LOUD_CHAT, _LoudChat, _ChatConfig)
    bridges.register_adapter(READING_CHAT, _ReadingChat, _ChatConfig)
    bridges._room_service = RoomService(
        provisioning=provisioning,
        room_store=RoomStore(),
        agent_store=AgentStore(),
        client_lifecycle=clients,
        collab_lifecycle=bridges,
        collab_bridge_store=CollaborationBridgeStore(),
        resource_service=ResourceService(
            reference_store=ReferenceStore(),
            reference_type_store=ReferenceTypeStore(),
            document_store=DocumentStore(),
            package_store=PackageStore(),
            room_link_store=RoomLinkStore(),
            session_factory=session_factory,
        ),
        session_factory=session_factory,
        room_cache=room_cache,
    )
    BridgeSignals(lifecycle=bridges, bus=bus)
    clients.add_agents_changed_listener(bridges.agents_changed)
    await bus.start()
    await asyncio.wait_for(bus.connected.wait(), TIMEOUT)
    return _Process(
        lease=lease,
        ownership=ownership,
        bus=bus,
        writer=writer,
        listener=listener,
        clients=clients,
        bridges=bridges,
        tasks=[
            asyncio.create_task(lease.run()),
            asyncio.create_task(writer.run()),
        ],
    )


@dataclass
class _Bridge:
    bridge_id: str
    client_id: str
    room_id: str
    transport_room_id: str
    speaker_id: str
    speaker: str


@pytest.fixture
def platform() -> AsyncIterator[_Platform] | Any:
    platform = _Platform()
    _Chat.platform = platform
    return platform


@pytest.fixture
async def bridge(session_factory: async_sessionmaker[AsyncSession]) -> _Bridge:
    """A bridge on the fake platform carrying one room, bridged to `CHANNEL`,
    and someone in the room whose messages the bridge relays out."""
    suffix = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        bridge_client = Client(
            transport_user_id=f"@switch-bridge-{suffix}:test",
            display_name="bridge",
            type="bridge",
        )
        speaker = Client(
            transport_user_id=f"@speaker-{suffix}:test",
            display_name="speaker",
            type="user",
        )
        session.add_all([bridge_client, speaker])
        await session.flush()
        row = CollaborationBridge(
            type=CHAT,
            display_name="Fake",
            connection_config={"token": "first"},
            client_id=bridge_client.id,
            status="active",
            channel_creation_enabled=False,
            preconfigured=False,
        )
        session.add(row)
        await session.flush()
        room = Room(
            transport_room_id=f"!room-{suffix}:test",
            name="bridged",
            description="",
            bridge_id=row.id,
            external_channel_id=CHANNEL,
            channel_type="channel_public",
        )
        session.add(room)
        await session.flush()
        await RoomStore().add_client(session, bridge_client.id, room.id)
        await RoomStore().add_client(session, speaker.id, room.id)
        await session.commit()
        return _Bridge(
            bridge_id=row.id,
            client_id=bridge_client.id,
            room_id=room.id,
            transport_room_id=room.transport_room_id,
            speaker_id=speaker.id,
            speaker=speaker.transport_user_id,
        )


@pytest.fixture
async def processes(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[list[_Process]]:
    started: list[_Process] = []
    try:
        yield started
    finally:
        for process in started:
            await process.stop()


async def _boot_two(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
    processes: list[_Process],
) -> tuple[_Process, _Process]:
    for _ in range(2):
        process = await _process(postgres_url, session_factory)
        processes.append(process)
        await process.boot()
    # The first balance of each cannot see the other; balance once more now
    # that both leases are there, as the interval would.
    for process in processes:
        await process.ownership.balance()
    for process in processes:
        await process.settled()
    return processes[0], processes[1]


def _holder(
    two: tuple[_Process, _Process], bridge_id: str
) -> tuple[_Process, _Process]:
    a, b = two
    holders = [p for p in (a, b) if p.bridges.holds(bridge_id)]
    assert len(holders) == 1
    return (a, b) if holders[0] is a else (b, a)


async def _say(
    session_factory: async_sessionmaker[AsyncSession],
    bridge: _Bridge,
    body: str,
    *,
    room_id: str | None = None,
) -> str:
    """Someone in Switch writes in the room, for the bridge to relay out."""
    event_id = f"sw_{uuid.uuid4().hex}"
    async with session_factory() as session:
        await MessageStore().create(
            session,
            Message(
                room_id=room_id or bridge.room_id,
                transport_event_id=event_id,
                sender_id=bridge.speaker,
                sender_client_id=bridge.speaker_id,
                sender_name="speaker",
                event_type="m.room.message",
                msgtype="m.text",
                body=body,
                formatted_body=None,
                content={"body": body, "sender_name": "speaker"},
            ),
            [],
        )
        await session.commit()
    return event_id


async def _eventually(check: Callable[[], bool]) -> None:
    async with asyncio.timeout(TIMEOUT):
        while not check():
            await asyncio.sleep(0.02)


async def _posted(platform: _Platform, count: int) -> list[str]:
    await _eventually(lambda: len(platform.posts) >= count)
    # Long enough for a second relay, had there been one, to have posted.
    await asyncio.sleep(0.5)
    return platform.posted()


async def _room_bodies(
    session_factory: async_sessionmaker[AsyncSession], room_id: str, sender: str
) -> list[str | None]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Message.body)
                .where(
                    Message.room_id == room_id,
                    Message.sender_id == sender,
                    Message.event_type == "m.room.message",
                )
                .order_by(Message.seq)
            )
        ).all()
    return list(rows)


class TestOneConnection:
    async def test_one_process_listens_and_the_other_runs_quietly(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )

        # A bridge connects in its own task, after it is started.
        await _eventually(lambda: len(platform.listening) == 1)
        await asyncio.sleep(0.5)
        assert len(platform.listening) == 1
        held = holder.bridges.get(bridge.bridge_id)
        copy = quiet.bridges.get(bridge.bridge_id)
        assert held is not None and held.active
        assert copy is not None and not copy.active
        assert platform.listening == [held.adapter]

    async def test_a_reply_is_posted_once(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        await _boot_two(postgres_url, session_factory, processes)

        await _say(session_factory, bridge, "hello channel")

        assert await _posted(platform, 1) == ["hello channel"]


class TestHandingOver:
    async def test_the_channel_is_told_once_that_it_is_connected(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        await _boot_two(postgres_url, session_factory, processes)
        await _eventually(lambda: len(platform.connection_notices) >= 1)
        # Long enough for the quiet copy to have said it too, had it.
        await asyncio.sleep(0.3)

        assert platform.connection_notices == [CHANNEL]

    async def test_the_next_holder_resumes_with_no_repeat_and_no_gap(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await _say(session_factory, bridge, "one")
        await _posted(platform, 1)

        await holder.stop()
        # Said while no process listens for the bridge.
        await _say(session_factory, bridge, "two")
        await other.ownership.balance()
        await _say(session_factory, bridge, "three")

        assert await _posted(platform, 3) == ["one", "two", "three"]
        assert other.bridges.holds(bridge.bridge_id)
        assert len(platform.listening) == 1
        # The next holder finds the channel told already.
        assert platform.connection_notices == [CHANNEL]

    async def test_a_bridge_that_fails_to_stop_still_closes_its_connection(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """The hand-over's stop raised before it reached the adapter. The
        lease is let go of all the same, so the connection is closed first:
        the next holder's must not run beside it."""
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None
        await _eventually(lambda: platform.listening == [held.adapter])
        held._activity_publisher = _PublisherThatFailsToStop()  # type: ignore[assignment]

        # As `main` shuts a process down: its owned work, then its lease.
        await holder.ownership.stop()
        await holder.lease.stop()
        await other.ownership.balance()

        assert holder.bridges.get(bridge.bridge_id) is None
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None and taken.active
        await _eventually(lambda: platform.listening == [taken.adapter])

    async def test_what_the_last_holder_posted_is_not_posted_again(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """A holder that died after posting a message and before storing how
        far it had got leaves the message for the next holder to read again.
        Its claim on the post is what stops the second one."""
        posted = await _say(session_factory, bridge, "posted before it died")
        async with session_factory() as session:
            session.add(
                BridgeMessageMap(
                    bridge_id=bridge.bridge_id,
                    external_channel_id=CHANNEL,
                    transport_event_id=posted,
                    external_post_id="post-from-the-last-holder",
                )
            )
            await session.commit()

        await _boot_two(postgres_url, session_factory, processes)
        await _say(session_factory, bridge, "said after")

        assert await _posted(platform, 1) == ["said after"]

    async def test_a_post_the_last_holder_claimed_and_never_sent_is_posted(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """A holder that died between claiming a message and posting it
        leaves a claim with no post. The next holder reaches it once that
        holder's lease has lapsed, by when the claim is long past any post in
        flight, and posts it. A claim as fresh as a post in flight is left."""
        claims = {
            "claimed before it died": func.now() - timedelta(seconds=30),
            "claimed just now": func.now(),
        }
        for body, claimed_at in claims.items():
            event_id = await _say(session_factory, bridge, body)
            async with session_factory() as session:
                session.add(
                    BridgeMessageMap(
                        bridge_id=bridge.bridge_id,
                        external_channel_id=CHANNEL,
                        transport_event_id=event_id,
                        external_post_id=None,
                        created_at=claimed_at,
                    )
                )
                await session.commit()

        await _boot_two(postgres_url, session_factory, processes)
        await _say(session_factory, bridge, "said after")

        assert await _posted(platform, 2) == ["claimed before it died", "said after"]

    async def test_a_post_delivered_again_to_the_next_holder_is_stored_once(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """As Slack does with an event whose acknowledgement it did not get:
        the holder stored it and stopped before acknowledging it, and the
        platform delivers it again to whoever listens next."""
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await platform.say(user_id="U1", text="only once", ref="m1")
        await holder.stop()
        await other.ownership.balance()

        await platform.say(user_id="U1", text="only once", ref="m1")

        async with session_factory() as session:
            people = (
                await session.scalars(
                    select(ExternalUser.client_id).where(
                        ExternalUser.bridge_id == bridge.bridge_id
                    )
                )
            ).all()
            person = await session.get(Client, people[0])
        assert len(people) == 1 and person is not None
        assert await _room_bodies(
            session_factory, bridge.room_id, person.transport_user_id
        ) == ["only once"]

    async def test_what_was_said_while_none_listened_is_read_back_once(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """On a platform that sends nothing again to a connection that was
        not open, the next holder reads back from shortly before the last
        one let go: what was said in between reaches the room, and what the
        last holder had heard is not stored twice."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await platform.say(user_id="U1", text="heard", ref="m1")
        await holder.stop()
        platform.say_unheard(user_id="U1", text="missed", ref="m2")
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await _eventually(lambda: _read_back_by(platform, taken.adapter) is not None)
        await platform.say(user_id="U1", text="heard after", ref="m3")

        since = _read_back_by(platform, taken.adapter)
        assert since is not None and since < platform.history[0][0]
        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "heard",
            "missed",
            "heard after",
        ]

    async def test_a_post_read_back_after_it_was_handled_is_not_handled_again(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The read-back hands on again what the last holder heard just
        before it let go. Its rows are written once, and what handling a post
        does besides (a card answer, a Switch Trust check and its notice, an
        upload) does not run again either."""
        handled: list[str] = []
        handle = CollaborationCore._handle_inbound_message

        async def counting(core: CollaborationCore, msg: InboundMessage) -> str | None:
            handled.append(msg.message_ref)
            return await handle(core, msg)

        monkeypatch.setattr(CollaborationCore, "_handle_inbound_message", counting)
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await platform.say(user_id="U1", text="heard", ref="m1")
        await holder.stop()
        platform.say_unheard(user_id="U1", text="missed", ref="m2")
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await _eventually(lambda: _read_back_by(platform, taken.adapter) is not None)

        assert handled == ["m1", "m2"]
        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "heard",
            "missed",
        ]

    async def test_a_bridge_turned_back_on_reads_nothing_back(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """What was said while a bridge was paused is not bridged in when it
        is turned back on: nobody wanted it heard."""
        await _reading(session_factory, bridge)
        await _boot_two(postgres_url, session_factory, processes)

        await _set_status(session_factory, bridge, "inactive")
        for process in processes:
            await process.bridges.reconcile_bridge(bridge.bridge_id)
        await _eventually(lambda: platform.listening == [])
        platform.say_unheard(user_id="U1", text="said while paused", ref="m1")
        await _set_status(session_factory, bridge, "active")
        for process in processes:
            await process.bridges.reconcile_bridge(bridge.bridge_id)
        await _eventually(lambda: len(platform.listening) == 1)
        await platform.say(user_id="U1", text="said once on", ref="m2")

        person = await _person(session_factory, bridge)
        await _eventually_bodies(session_factory, bridge, person, ["said once on"])
        holder = next(p for p in processes if p.bridges.holds(bridge.bridge_id))
        restarted = holder.bridges.get(bridge.bridge_id)
        assert restarted is not None
        await asyncio.sleep(0.5)
        assert _read_back_by(platform, restarted.adapter) is None
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "said once on"
        ]

    async def test_what_is_said_as_delivery_settles_is_read_back_again(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A post the platform did not yet deliver to the connection that
        just opened, said after the read-back, is read back once delivery has
        settled, and what both read-backs read is stored once."""
        monkeypatch.setattr(_ReadingChat, "listening_settles_seconds", 0.5)
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await platform.say(user_id="U1", text="heard", ref="m1")
        await holder.stop()
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await _eventually(lambda: _read_back_by(platform, taken.adapter) is not None)
        platform.say_undelivered(user_id="U1", text="said as it opened", ref="m2")
        await _eventually(
            lambda: (
                [r for r, _ in platform.read_backs if r is taken.adapter]
                == [taken.adapter, taken.adapter]
            )
        )

        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "heard",
            "said as it opened",
        ]

    async def test_the_read_back_waits_until_the_platforms_events_arrive(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """Read before then, what was said between the read and the events
        arriving would be in neither."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await holder.stop()
        platform.live = False
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await asyncio.sleep(1.0)
        assert _read_back_by(platform, taken.adapter) is None

        platform.live = True
        await _eventually(lambda: _read_back_by(platform, taken.adapter) is not None)

    async def test_a_connection_up_before_the_bridge_starts_reads_its_channels(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """A shared connection can be listening before the bridge has loaded
        its channels; read back then, it would read none and be done."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await platform.say(user_id="U1", text="heard", ref="m1")
        await holder.stop()
        platform.up_before_start = True
        platform.say_unheard(user_id="U1", text="missed", ref="m2")
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await _eventually(lambda: _read_back_by(platform, taken.adapter) is not None)

        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "heard",
            "missed",
        ]

    async def test_a_live_message_waits_for_the_read_back_under_way(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """What was said while none listened reaches the room before what is
        said while it is read back."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await platform.say(user_id="U1", text="heard", ref="m1")
        await holder.stop()
        platform.say_unheard(user_id="U1", text="missed", ref="m2")
        platform.read_back_gate = asyncio.Event()
        platform.reading_back.clear()
        await other.ownership.balance()
        await _eventually(platform.reading_back.is_set)

        live = asyncio.create_task(
            platform.say(user_id="U1", text="said meanwhile", ref="m3")
        )
        await asyncio.sleep(0.5)
        assert not live.done()
        platform.read_back_gate.set()
        await live

        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "heard",
            "missed",
            "said meanwhile",
        ]

    async def test_a_live_message_said_while_it_waits_waits_too(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """A connection can deliver before the platform reads as listening,
        as an early bot's socket on Mattermost does: that message waits too."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await holder.stop()
        platform.say_unheard(user_id="U1", text="missed", ref="m1")
        platform.live = False
        await other.ownership.balance()

        live = asyncio.create_task(
            platform.say(user_id="U1", text="said meanwhile", ref="m2")
        )
        await asyncio.sleep(0.5)
        assert not live.done()
        platform.live = True
        await live

        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "missed",
            "said meanwhile",
        ]

    async def test_a_live_message_while_the_adapter_starts_waits_too(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """Discord delivers while its adapter is still starting, syncing its
        commands: what arrives then waits for the read-back too, which reads
        once the adapter has started."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await holder.stop()
        platform.say_unheard(user_id="U1", text="missed", ref="m1")
        platform.start_gate = asyncio.Event()
        platform.reading_back.clear()
        await other.ownership.balance()
        await _eventually(lambda: bool(platform.listening))

        live = asyncio.create_task(
            platform.say(user_id="U1", text="said meanwhile", ref="m2")
        )
        await asyncio.sleep(0.5)
        assert not live.done()
        assert not platform.reading_back.is_set()
        platform.start_gate.set()
        await live

        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "missed",
            "said meanwhile",
        ]

    async def test_a_bridge_let_go_of_before_it_read_back_reads_back_as_it_stops(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """The next holder reads back only from when this one let go, so what
        was said before this one read back would be lost with it."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await holder.stop()
        platform.say_unheard(user_id="U1", text="missed", ref="m1")
        platform.live = False
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await asyncio.sleep(0.5)
        assert _read_back_by(platform, taken.adapter) is None

        await other.stop()

        assert _read_back_by(platform, taken.adapter) is not None
        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == ["missed"]

    async def test_a_bridge_restarted_in_place_reads_nothing_back(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """Only a take-over knows since when nobody listened, and it reads
        back once: a restart of the bridge later reads nothing."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await holder.stop()
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await _eventually(lambda: _read_back_by(platform, taken.adapter) is not None)

        await other.bridges.restart(bridge.bridge_id)
        restarted = other.bridges.get(bridge.bridge_id)
        assert restarted is not None and restarted is not taken
        await platform.say(user_id="U1", text="after the restart", ref="m1")
        await asyncio.sleep(0.5)

        assert _read_back_by(platform, restarted.adapter) is None


def _read_back_by(platform: _Platform, adapter: PlatformAdapter) -> datetime | None:
    """When this copy of the bridge read back from, once it has."""
    return next(
        (since for reader, since in platform.read_backs if reader is adapter), None
    )


async def _reading(
    session_factory: async_sessionmaker[AsyncSession], bridge: _Bridge
) -> None:
    """Put the bridge on the platform that does not deliver again."""
    async with session_factory() as session:
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge.bridge_id)
            .values(type=READING_CHAT)
        )
        await session.commit()


async def _set_status(
    session_factory: async_sessionmaker[AsyncSession], bridge: _Bridge, status: str
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge.bridge_id)
            .values(status=status)
        )
        await session.commit()


async def _eventually_bodies(
    session_factory: async_sessionmaker[AsyncSession],
    bridge: _Bridge,
    person: str,
    bodies: list[str],
) -> None:
    async with asyncio.timeout(TIMEOUT):
        while await _room_bodies(session_factory, bridge.room_id, person) != bodies:
            await asyncio.sleep(0.05)


async def _person(
    session_factory: async_sessionmaker[AsyncSession], bridge: _Bridge
) -> str:
    """The one person who spoke on the bridge, as the room knows them."""
    async with session_factory() as session:
        people = (
            await session.scalars(
                select(ExternalUser.client_id).where(
                    ExternalUser.bridge_id == bridge.bridge_id
                )
            )
        ).all()
        assert len(people) == 1
        person = await session.get(Client, people[0])
    assert person is not None
    return person.transport_user_id


class TestChangesMadeElsewhere:
    async def test_an_edit_through_the_quiet_process_reaches_the_holder(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )

        # What the gateway's edit route does: store the config, then restart.
        async with session_factory() as session:
            await session.execute(
                update(CollaborationBridge)
                .where(CollaborationBridge.id == bridge.bridge_id)
                .values(connection_config={"token": "second"})
            )
            await session.commit()
        await quiet.bridges.restart(bridge.bridge_id)

        await _eventually(
            lambda: [chat.config.token for chat in platform.listening] == ["second"]
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None and held.active
        assert platform.listening == [held.adapter]

    async def test_what_a_bridge_learned_and_stored_restarts_no_copy(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """Teams stores the service URL and each channel's team as it learns
        them from traffic, in the bridge's config. That is not an edit: the
        re-check restarts no copy of the bridge for it."""
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))
        running = [p.bridges.get(bridge.bridge_id) for p in (holder, quiet)]

        await holder.bridges._persist_service_url(
            bridge.bridge_id, TENANT_ZERO_ID, "https://smba.example/emea/"
        )
        await holder.bridges._persist_channel_team(
            bridge.bridge_id, TENANT_ZERO_ID, "C9", "team-9"
        )
        for process in (holder, quiet):
            await process.bridges.reconcile_all()

        assert [p.bridges.get(bridge.bridge_id) for p in (holder, quiet)] == running

    async def test_a_default_team_a_bridge_changed_rebuilds_only_the_quiet_copy(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """A Teams bridge on the distributed app stores the first team it
        joins as its default team, and clears one it leaves. That is an edit:
        a copy still built from the old row would create channels in the wrong
        team, or none. The copy that made the change already runs with it, so
        it is left running."""
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))
        held = holder.bridges.get(bridge.bridge_id)

        async def change(expected: str | None, team_id: str | None) -> bool:
            copy = quiet.bridges.get(bridge.bridge_id)
            changed = await holder.bridges._write_default_team(
                bridge.bridge_id, TENANT_ZERO_ID, expected, team_id
            )
            for process in (holder, quiet):
                await process.bridges.reconcile_all()
            if changed:
                await _eventually(
                    lambda: quiet.bridges.get(bridge.bridge_id) is not copy
                )
                await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))
            assert holder.bridges.get(bridge.bridge_id) is held
            return changed

        async def stored_team() -> object:
            async with session_factory() as session:
                stored = await session.get(CollaborationBridge, bridge.bridge_id)
            assert stored is not None
            return stored.connection_config.get("team_id")

        assert await change(None, "team-9")
        assert await stored_team() == "team-9"

        # A team joined later is not the default: the first one is kept.
        assert not await change(None, "team-10")
        assert await stored_team() == "team-9"

        assert await change("team-9", None)
        assert await stored_team() is None

    async def test_a_recheck_while_a_default_team_is_being_written_restarts_nothing(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A re-check in the holder's own process can read the row after the
        write has committed and before it has been recorded as the one the
        holder runs from. It is the holder's own write, so it restarts
        nothing."""
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))
        held = holder.bridges.get(bridge.bridge_id)
        committed = asyncio.Event()
        release = asyncio.Event()
        store = holder.bridges._bridge_store
        replace_team = store.replace_team

        async def replace_then_pause_after_commit(
            session: AsyncSession,
            bridge_id: str,
            *,
            expected: str | None,
            team_id: str | None,
        ) -> CollaborationBridge | None:
            written = await replace_team(
                session, bridge_id, expected=expected, team_id=team_id
            )
            commit = session.commit

            async def commit_then_pause() -> None:
                await commit()
                committed.set()
                await release.wait()

            session.commit = commit_then_pause  # type: ignore[method-assign]
            return written

        monkeypatch.setattr(store, "replace_team", replace_then_pause_after_commit)

        writing = asyncio.create_task(
            holder.bridges._write_default_team(
                bridge.bridge_id, TENANT_ZERO_ID, None, "team-9"
            )
        )
        await committed.wait()
        await holder.bridges.reconcile_bridge(bridge.bridge_id)
        assert holder.bridges.get(bridge.bridge_id) is held

        release.set()
        assert await writing
        await holder.bridges.reconcile_bridge(bridge.bridge_id)
        assert holder.bridges.get(bridge.bridge_id) is held

    async def test_a_bridge_removed_through_the_quiet_process_stops_listening(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )

        await quiet.bridges.remove(bridge.bridge_id)

        await _eventually(lambda: platform.listening == [])
        await _eventually(lambda: holder.bridges.get(bridge.bridge_id) is None)
        assert not holder.bridges.holds(bridge.bridge_id)

    async def test_a_room_bridged_through_the_quiet_process_is_relayed(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )

        with tenant_scope(TENANT_ZERO_ID):
            created = await quiet.bridges._room_service.create_room(
                RoomCreateConfig(
                    name="second",
                    description="",
                    bridge_id=bridge.bridge_id,
                    external_channel_id="C2",
                    channel_type="channel_public",
                    created_by_kind="system",
                )
            )
        async with session_factory() as session:
            await RoomStore().add_client(session, bridge.speaker_id, created.room.id)
            await session.commit()
        await _say(session_factory, bridge, "in the new room", room_id=created.room.id)

        await _eventually(lambda: len(platform.posts) >= 1)
        assert platform.posts[0][0] == "C2"
        assert platform.posted() == ["in the new room"]


class TestPeopleOnThePlatform:
    async def test_a_person_minted_by_the_quiet_process_is_known_to_the_holder(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        copy = quiet.bridges.get(bridge.bridge_id)
        assert copy is not None
        # The copy comes up in its own task, after it is started.
        await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))

        # A webhook delivery reaching the quiet process: it mints the person.
        await copy.adapter.hear(_post(user_id="U7", text="first words", ref="m1"))  # type: ignore[attr-defined]
        await _say(session_factory, bridge, "answer")
        # The holder relays the room out: the person's own words are not
        # echoed back to them, though the holder never minted them.
        assert await _posted(platform, 1) == ["answer"]

        # Then the platform tells the holder about them: adopted, not minted
        # a second time.
        await platform.say(user_id="U7", text="second words", ref="m2")

        async with session_factory() as session:
            people = (
                await session.scalars(
                    select(ExternalUser.client_id).where(
                        ExternalUser.bridge_id == bridge.bridge_id
                    )
                )
            ).all()
            person = await session.get(Client, people[0])
        assert len(people) == 1 and person is not None
        assert await _room_bodies(
            session_factory, bridge.room_id, person.transport_user_id
        ) == ["first words", "second words"]
        assert platform.posted() == ["answer"]

    async def test_two_people_whose_names_read_alike_stay_two_people(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        """`ann.marie` and `ann-marie` sanitize to the same client localpart.
        The second to speak is a person of their own, not the first."""
        await _boot_two(postgres_url, session_factory, processes)

        await platform.say(user_id="Ann.Marie", text="from the first", ref="m1")
        await platform.say(user_id="Ann-Marie", text="from the second", ref="m2")

        async with session_factory() as session:
            people = dict(
                (
                    await session.execute(
                        select(ExternalUser.external_user_id, Client.transport_user_id)
                        .join(Client, Client.id == ExternalUser.client_id)
                        .where(ExternalUser.bridge_id == bridge.bridge_id)
                    )
                )
                .tuples()
                .all()
            )
        assert set(people) == {"Ann.Marie", "Ann-Marie"}
        assert people["Ann.Marie"] != people["Ann-Marie"]
        assert await _room_bodies(
            session_factory, bridge.room_id, people["Ann.Marie"]
        ) == ["from the first"]
        assert await _room_bodies(
            session_factory, bridge.room_id, people["Ann-Marie"]
        ) == ["from the second"]


class TestAPlatformThatCannotKeepQuiet:
    """Every process listens to it, so every process hears each post. The
    room still gets each one once: what a post writes is numbered from it."""

    async def test_a_post_every_process_hears_is_stored_once(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        await _loud(session_factory, bridge)
        await _boot_two(postgres_url, session_factory, processes)
        await _eventually(lambda: len(platform.listening) == 2)

        await platform.say(user_id="U3", text="heard twice", ref="m9")
        await platform.command(user_id="U3", command="help", ref="m10")

        async with session_factory() as session:
            rows = (
                await session.execute(
                    select(Message.event_type, Message.body).where(
                        Message.room_id == bridge.room_id,
                        Message.event_type.in_(
                            ["m.room.message", "com.switch.command"]
                        ),
                    )
                )
            ).all()
        assert sorted(event_type for event_type, _ in rows) == [
            "com.switch.command",
            "m.room.message",
        ]

    async def test_a_reply_is_still_posted_once(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[_Process],
        platform: _Platform,
        bridge: _Bridge,
    ) -> None:
        await _loud(session_factory, bridge)
        await _boot_two(postgres_url, session_factory, processes)

        await _say(session_factory, bridge, "relayed by the holder alone")

        assert await _posted(platform, 1) == ["relayed by the holder alone"]


async def _loud(
    session_factory: async_sessionmaker[AsyncSession], bridge: _Bridge
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge.bridge_id)
            .values(type=LOUD_CHAT)
        )
        await session.commit()
