"""Sending and receiving over Postgres.

These run against a real database because the whole point of the transport is
what the table ends up holding — the seq allocation, the denormalised columns
and the attachment row are the behaviour, not an implementation detail behind
it.

What is deliberately not implemented is tested too: a transport that quietly
returns nothing would look like a working deployment with a silent room, which
is the one failure this codebase refuses to ship.

Every transport here shares the room delivery cache, as in production. The
cache must not change anything a test here can observe.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.clients.admin_messages import SENDER_IS_APP_MARKER
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    ClientRoom,
    Message,
    Room,
    Tenant,
    TenantUsage,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.media_store import MediaStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.usage_store import UsageStore
from switch_core.delivery.send_ceilings import CeilingReached, SendCeilings
from switch_core.delivery.send_limits import (
    SWITCH_ADDITIONS_MAX_CHARS,
    MessageTooLong,
    SendLimits,
    SendRateLimited,
)
from switch_core.events import COMMAND_EVENT_TYPE
from switch_core.observability.catalogue import MESSAGES_REFUSED
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.observability.throttle import WarningThrottle
from switch_core.provisioning.postgres import PostgresProvisioning
from switch_core.tenant_context import current_tenant_id, tenant_scope
from switch_core.transport import (
    DeliveryDeferred,
    InboundCustomEvent,
    InboundMedia,
    InboundMembership,
    InboundMessage,
    MessageTransport,
    RoomRef,
    TransportError,
    TransportHandlers,
)
from switch_core.transport import observer as observer_module
from switch_core.transport import postgres as postgres_module
from switch_core.transport.cursors import FromHead
from switch_core.transport.ephemeral import EphemeralBus
from switch_core.transport.invites import InviteBus
from switch_core.transport.observer import (
    IgnoreParticipantMessages,
    ParticipantMessage,
    ParticipantMessageObserver,
)
from switch_core.transport.postgres import (
    DELIVERY_PAGE,
    ExtraRooms,
    PostgresTransport,
)
from switch_core.transport.room_cache import RoomCacheLimits, RoomDeliveryCache
from switch_core.trust.client import TrustCheckResult, trust_annotation
from tests.conftest import RLSHarness
from tests.routing import router_on

# The room cache `_transport` hands out. One per session factory, because that
# is what the process has: one, shared by every transport built on the same
# pool. Emptied per test by `_fresh_caches`.
_CACHES: dict[int, RoomDeliveryCache] = {}


@pytest.fixture(autouse=True)
def _fresh_caches() -> Iterator[None]:
    _CACHES.clear()
    yield
    _CACHES.clear()


def _room_cache(
    session_factory: async_sessionmaker[AsyncSession],
) -> RoomDeliveryCache:
    cache = _CACHES.get(id(session_factory))
    if cache is None:
        cache = RoomDeliveryCache(
            session_factory=session_factory,
            message_store=MessageStore(),
            limits=RoomCacheLimits(
                max_bytes=64 * 1024 * 1024,
                max_rooms=1000,
                max_rows_per_room=1000,
                max_age_seconds=300.0,
            ),
            page=DELIVERY_PAGE,
        )
        _CACHES[id(session_factory)] = cache
    return cache


async def _make_room(session: AsyncSession) -> tuple[str, str, str, str]:
    """Insert the Room and Client a send depends on.

    Returns (room uuid, transport room id, client id, client mxid).
    """
    suffix = uuid.uuid4().hex[:8]
    client = Client(
        transport_user_id=f"@agent-{suffix}:test",
        display_name="agent one",
        type="agent",
    )
    session.add(client)
    await session.flush()
    room = Room(transport_room_id=f"!room-{suffix}:test", name="a room", description="")
    session.add(room)
    await session.flush()
    return room.id, room.transport_room_id, client.id, client.transport_user_id


async def _make_client(session: AsyncSession, label: str) -> tuple[str, str]:
    """Insert one more Client. Returns (client id, client mxid)."""
    client = Client(
        transport_user_id=f"@{label}-{uuid.uuid4().hex[:8]}:test",
        display_name=label,
        type="agent",
    )
    session.add(client)
    await session.flush()
    return client.id, client.transport_user_id


async def _watched_room(transport: PostgresTransport) -> str:
    """Wait until the transport is watching a room, and name it.

    `receive_forever` resolves memberships against the database before it
    subscribes, so a test that sends immediately after starting it would race
    the subscription rather than test anything. A room enters `_watching` when
    it is claimed, before those reads, and `_cursors` only once it is
    subscribed, so the cursor is what this waits for.
    """
    for _ in range(200):
        for room_id in transport._watching:
            if room_id in transport._cursors:
                return room_id
        await asyncio.sleep(0.01)
    raise AssertionError("the transport never started watching a room")


async def _settled(transport: PostgresTransport) -> None:
    """Wait until a transport has nothing left to read."""
    for _ in range(500):
        if not transport._pending and not transport._delivering:
            return
        await asyncio.sleep(0.005)
    raise AssertionError("the transport never finished delivering")


class _FakeListener:
    """Stands in for the notify listener, so a test can say "the room moved".

    The real listener is a trigger and a LISTEN, covered by its own tests
    against a live database. What matters here is what the transport does when
    it is woken, which is a question about cursors and conversion.
    """

    def __init__(self) -> None:
        self.wakers: dict[str, set] = {}
        self.types: dict[str, frozenset[str] | None] = {}

    def subscribe(
        self, room_id: str, waker, *, types: frozenset[str] | None = None
    ) -> None:
        self.wakers.setdefault(room_id, set()).add(waker)
        self.types[room_id] = types

    def unsubscribe(self, room_id: str, waker) -> None:
        self.wakers.get(room_id, set()).discard(waker)

    async def announce(self, room_id: str) -> None:
        """Say the room moved, and wait for the reading it provokes.

        A waker only notes the room now — each transport reads on its own
        loop, so that a client whose handler is slow cannot hold up anyone
        else's delivery. Waiting for those loops to go idle is what makes a
        test assert on what was delivered rather than on the timing.
        """
        woken = []
        for waker in list(self.wakers.get(room_id, ())):
            await waker(room_id)
            woken.append(waker.__self__)
        for transport in woken:
            await _settled(transport)


class _Received:
    """Collects what the transport handed to each handler."""

    def __init__(self) -> None:
        self.events: list[object] = []

    def handlers(
        self,
        *,
        on_invite: object | None = None,
        on_message: object | None = None,
        on_removed: object | None = None,
    ) -> TransportHandlers:
        return TransportHandlers(
            on_message=on_message or self._take,  # type: ignore[arg-type]
            on_media=self._take,
            on_member_event=self._take,
            on_custom_event=self._take,
            on_invite=on_invite,  # type: ignore[arg-type]
            on_removed=on_removed,  # type: ignore[arg-type]
        )

    async def _take(self, _room, event) -> None:
        self.events.append(event)


def _transport(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    client_id: str,
    user_id: str,
    tenant_id: str = TENANT_ZERO_ID,
    listener: _FakeListener | None = None,
    ephemeral: EphemeralBus | None = None,
    invites: InviteBus | None = None,
    actor_role: str = "agent",
    message_observer: ParticipantMessageObserver | None = None,
    send_limits: SendLimits | None = None,
    extra_rooms: ExtraRooms | None = None,
) -> PostgresTransport:
    """A transport for `client_id`, acting in `tenant_id`.

    The tenant is handed in because production hands it in: a transport is
    built by `ClientFactory.transport_for` from a client that took it off
    its own `clients` row, so there is nothing here for the transport to
    look up and nothing ambient for it to fall back to. The default is the
    tenant the `session_factory` fixture binds, which is the one every row
    these tests write lands in; the handful that arrange their own tenant
    pass it, and those are the tests where the value is the point.
    """
    return PostgresTransport(
        user_id=user_id,
        client_id=client_id,
        tenant_id=tenant_id,
        display_name="agent one",
        actor_role=actor_role,
        session_factory=session_factory,
        room_store=RoomStore(),
        message_store=MessageStore(),
        usage_store=UsageStore(),
        media_store=MediaStore(),
        listener=listener or _FakeListener(),
        invites=invites or InviteBus(),
        ephemeral=ephemeral or EphemeralBus.local_only(),
        room_cache=_room_cache(session_factory),
        message_observer=message_observer or IgnoreParticipantMessages(),
        router=router_on(session_factory, send_limits=send_limits),
        extra_rooms=extra_rooms or ExtraRooms(8),
    )


class TestConformsToThePort:
    def test_it_is_a_message_transport(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        transport = _transport(session_factory, client_id="c", user_id="@a:test")
        assert isinstance(transport, MessageTransport)


class TestSendLimits:
    """What a person or an agent sends is admitted where it enters Switch
    (`admit_message`), refused there when it is too long or comes too fast,
    and held to the length again before it reaches the router; whatever else
    writes to a room is held to the same length by the router itself."""

    async def _bodies(
        self, session_factory: async_sessionmaker[AsyncSession], room_id: str
    ) -> list[str | None]:
        async with session_factory() as session:
            rows = await session.scalars(
                select(Message).where(Message.room_id == room_id).order_by(Message.seq)
            )
            return [r.body for r in rows]

    async def test_a_message_over_the_length_limit_is_refused_and_nothing_written(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            send_limits=_limits(max_message_chars=10, burst=100),
        )

        with pytest.raises(MessageTooLong, match="11 characters long"):
            await transport.send_message(
                transport_room_id, "x" * 11, sender_name="a", metered=True
            )
        await transport.send_message(
            transport_room_id, "x" * 10, sender_name="a", metered=True
        )

        assert await self._bodies(session_factory, room_id) == ["x" * 10]

    async def test_a_write_no_participant_sent_is_held_to_the_length_too(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            actor_role="system",
            send_limits=_limits(max_message_chars=10, burst=100),
        )

        row_limit = 10 + SWITCH_ADDITIONS_MAX_CHARS
        with pytest.raises(MessageTooLong, match=f"at most {row_limit:,}"):
            await transport.send_message(
                transport_room_id, "x" * (row_limit + 1), sender_name="a", metered=False
            )

        assert await self._bodies(session_factory, room_id) == []

    async def test_what_switch_writes_into_a_message_is_not_counted_against_its_sender(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A pasted log just under the limit, checked by Switch Trust only in
        part, carries the note that says so, past the limit as stored."""
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            actor_role="human",
            send_limits=_limits(max_message_chars=65_536, burst=100),
        )
        written = "x" * 65_496
        note = trust_annotation(
            TrustCheckResult(
                outcome="ok",
                policy_id=None,
                policy_name=None,
                checked_part="the first 20,000 characters",
            )
        )
        body = f"{written}\n\n{note}"
        assert len(body) == 65_599

        await transport.send_message(
            transport_room_id, body, sender_name="a", metered=True, authored=written
        )

        assert await self._bodies(session_factory, room_id) == [body]

    async def test_what_the_sender_wrote_is_still_held_to_the_limit(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            send_limits=_limits(max_message_chars=10, burst=100),
        )

        with pytest.raises(MessageTooLong, match="11 characters long"):
            await transport.send_message(
                transport_room_id,
                "x" * 11 + "\n\nnote",
                sender_name="a",
                metered=True,
                authored="x" * 11,
            )
        # Past the room for Switch's additions too, the row is refused.
        with pytest.raises(MessageTooLong):
            await transport.send_message(
                transport_room_id,
                "x" * 10 + "n" * (SWITCH_ADDITIONS_MAX_CHARS + 1),
                sender_name="a",
                metered=True,
                authored="x" * 10,
            )

        assert await self._bodies(session_factory, room_id) == []

    async def test_a_sender_past_its_burst_is_refused_on_admission_and_others_are_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            other_id, other_user = await _make_client(session, "other")
            session.add(ClientRoom(client_id=other_id, room_id=room_id))
            await session.commit()
        limits = _limits(max_message_chars=100, burst=3)
        flooder = _transport(
            session_factory, client_id=client_id, user_id=user_id, send_limits=limits
        )
        other = _transport(
            session_factory, client_id=other_id, user_id=other_user, send_limits=limits
        )
        other._router = flooder._router
        for n in range(3):
            flooder.admit_message(f"m{n}", transport_room_id)
            await flooder.send_message(
                transport_room_id, f"m{n}", sender_name="a", metered=True
            )

        with pytest.raises(SendRateLimited, match="3 at once") as refused:
            flooder.admit_message("m3", transport_room_id)
        assert refused.value.first
        with pytest.raises(SendRateLimited) as again:
            flooder.admit_message("m4", transport_room_id)
        assert not again.value.first

        other.admit_message("theirs", transport_room_id)
        await other.send_message(
            transport_room_id, "theirs", sender_name="b", metered=True
        )
        # Switch's own writes as the same client are not a participant's.
        await flooder.send_message(
            transport_room_id, "notice", sender_name="a", metered=False
        )

        assert await self._bodies(session_factory, room_id) == [
            "m0",
            "m1",
            "m2",
            "theirs",
            "notice",
        ]

    async def test_the_allowance_refills_with_time(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        now = [0.0]
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            send_limits=SendLimits(
                max_message_chars=100, burst=1, per_second=2.0, clock=lambda: now[0]
            ),
        )
        transport.admit_message("one", transport_room_id)
        with pytest.raises(SendRateLimited) as refused:
            transport.admit_message("two", transport_room_id)
        assert refused.value.retry_after == pytest.approx(0.5)

        now[0] = 0.5
        transport.admit_message("two", transport_room_id)

    async def test_an_admitted_message_takes_no_second_turn_as_it_is_written(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Admitted before Switch Trust checks it, so a refusal costs no
        check; written after, without being charged again."""
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            send_limits=_limits(max_message_chars=100, burst=1),
        )

        transport.admit_message("one", transport_room_id)
        await transport.send_message(
            transport_room_id, "one", sender_name="a", metered=True
        )
        with pytest.raises(SendRateLimited):
            transport.admit_message("two", transport_room_id)

        assert await self._bodies(session_factory, room_id) == ["one"]

    async def test_a_room_command_takes_a_turn_and_a_stop_never_waits(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A `!` command a person types on a platform is written as a command
        event, which sets Switch to work as a message does."""
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            actor_role="human",
            send_limits=_limits(max_message_chars=100, burst=2),
        )

        def command(name: str) -> dict[str, object]:
            return {"command": name, "args": "@helper", "user_id": user_id}

        await transport.send_event(
            transport_room_id, COMMAND_EVENT_TYPE, command("invite-agent")
        )
        transport.admit_message("hello", transport_room_id)
        await transport.send_message(
            transport_room_id, "hello", sender_name="a", metered=True
        )
        with pytest.raises(SendRateLimited):
            await transport.send_event(
                transport_room_id, COMMAND_EVENT_TYPE, command("set-alias")
            )
        await transport.send_event(
            transport_room_id, COMMAND_EVENT_TYPE, command("interrupt")
        )

        async with session_factory() as session:
            rows = await session.scalars(
                select(Message).where(Message.room_id == room_id).order_by(Message.seq)
            )
            written = [(r.event_type, (r.content or {}).get("command")) for r in rows]
        assert written == [
            (COMMAND_EVENT_TYPE, "invite-agent"),
            ("m.room.message", None),
            (COMMAND_EVENT_TYPE, "interrupt"),
        ]

    async def test_the_files_of_one_post_take_one_turn(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            send_limits=_limits(max_message_chars=100, burst=1),
        )
        transport.admit_message(None, transport_room_id)
        for index in range(3):
            await transport.send_media(
                transport_room_id,
                f"mxc://test/{index}",
                f"f{index}.txt",
                "text/plain",
                1,
                sender_name="a",
                metered=True,
                msgtype="m.file",
                group={"id": "post-1", "index": index, "total": 3},
            )
        with pytest.raises(SendRateLimited):
            transport.admit_message("next", transport_room_id)

        assert len(await self._bodies(session_factory, room_id)) == 3

    async def test_the_files_of_one_post_take_one_place_under_the_rooms_ceiling(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Admitted once, where the post enters, so a room with room for one
        more takes every file of it, then refuses the next post whole."""
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            send_limits=_limits(max_message_chars=100, burst=100),
        )
        transport._router.use_ceilings(
            SendCeilings(
                room_burst=1,
                room_per_minute=0.06,
                workspace_burst=100,
                workspace_per_minute=60.0,
                processes=1,
                clock=lambda: 0.0,
            )
        )
        transport.admit_message(None, transport_room_id)
        for index in range(3):
            await transport.send_media(
                transport_room_id,
                f"mxc://test/{index}",
                f"f{index}.txt",
                "text/plain",
                1,
                sender_name="a",
                metered=True,
                msgtype="m.file",
                group={"id": "post-1", "index": index, "total": 3},
            )
        with pytest.raises(CeilingReached) as refused:
            transport.admit_message("next", transport_room_id)

        assert refused.value.scope == "room"
        assert len(await self._bodies(session_factory, room_id)) == 3

    async def test_each_refusal_is_counted_by_reason_and_sender(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        registry = MetricsRegistry()
        install(registry)
        try:
            transport = _transport(
                session_factory,
                client_id=client_id,
                user_id=user_id,
                send_limits=_limits(max_message_chars=5, burst=1),
            )
            with pytest.raises(MessageTooLong):
                await transport.send_message(
                    transport_room_id, "too long", sender_name="a", metered=True
                )
            transport.admit_message("ok", transport_room_id)
            with pytest.raises(SendRateLimited):
                transport.admit_message("ok", transport_room_id)
            counted = sorted(
                (dict(point.attributes)["reason"], dict(point.attributes)["actor"])
                for payload in registry.collect()
                if payload.name == MESSAGES_REFUSED.name
                for point in payload.numbers
            )
        finally:
            uninstall()
        assert counted == [("rate_limited", "agent"), ("too_long", "agent")]


def _limits(*, max_message_chars: int, burst: int) -> SendLimits:
    """Limits whose allowance does not refill during a test."""
    return SendLimits(
        max_message_chars=max_message_chars,
        burst=burst,
        per_second=0.001,
        clock=lambda: 0.0,
    )


class TestMetering:
    """Every message a participant sends is counted against its tenant, in the
    same write as the message, so the two cannot disagree."""

    async def _usage(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> list[tuple[str, str, int]]:
        async with session_factory() as session:
            rows = await session.scalars(select(TenantUsage))
            return [(r.metric, r.client_id, r.amount) for r in rows]

    async def test_messages_and_media_are_counted_for_the_sender(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        await transport.send_message(
            transport_room_id, "one", sender_name="a", metered=True
        )
        await transport.send_message(
            transport_room_id, "two", sender_name="a", metered=True
        )
        await transport.send_media(
            transport_room_id,
            "blob://1",
            "report.pdf",
            "application/pdf",
            2048,
            sender_name="a",
            msgtype="m.file",
            metered=True,
        )

        assert await self._usage(session_factory) == [("messages", client_id, 3)]

    async def test_platform_events_are_not_counted(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # Reports, runtime state and receipts are how Switch works, not
        # something the tenant said, so they are not billed as messages.
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        await transport.send_event(
            transport_room_id, "com.switch.report.tool_call", {"tool": "Bash"}
        )

        assert await self._usage(session_factory) == []

    async def test_an_unmetered_send_is_stored_but_not_counted(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # What Switch posts on a participant's behalf — a greeting, a command
        # reply, an automatic refusal — is not something it chose to say.
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        await transport.send_message(
            transport_room_id, "unavailable", sender_name="a", metered=False
        )
        await transport.send_media(
            transport_room_id,
            "blob://1",
            "report.pdf",
            "application/pdf",
            2048,
            sender_name="a",
            msgtype="m.file",
            metered=False,
        )

        assert await self._usage(session_factory) == []
        async with session_factory() as session:
            stored = await session.scalars(
                select(Message).where(Message.room_id == room_id)
            )
            assert len(list(stored)) == 2

    async def test_the_count_survives_the_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # Deleting a room cascades to its messages; it must not refund them.
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        await transport.send_message(
            transport_room_id, "spent", sender_name="a", metered=True
        )
        async with session_factory() as session:
            await session.execute(delete(Room).where(Room.id == room_id))
            await session.commit()

        assert await self._usage(session_factory) == [("messages", client_id, 1)]


class _Recorder:
    def __init__(self) -> None:
        self.seen: list[ParticipantMessage] = []

    def observe(self, message: ParticipantMessage) -> None:
        self.seen.append(message)


class TestTheParticipantMessageObserver:
    """The observer hears what the tenant is metered for — what a participant
    chose to say — once per message, and only after it is committed."""

    async def test_a_metered_message_is_observed_with_what_the_transport_knows(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        recorder = _Recorder()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            actor_role="human",
            message_observer=recorder,
        )

        await transport.send_message(
            transport_room_id, "hello", sender_name="a", metered=True
        )

        assert recorder.seen == [
            ParticipantMessage(
                tenant_id=TENANT_ZERO_ID,
                room_id=room_id,
                sender_client_id=client_id,
                sender_role="human",
                sender_is_app=False,
                has_attachment=False,
                in_thread=False,
            )
        ]

    async def test_an_app_post_and_its_files_say_so(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The bridge's mark rides on the message and on a file sent alone, so
        an integration's post is told from a person's whichever it is."""
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        recorder = _Recorder()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            actor_role="human",
            message_observer=recorder,
        )
        marker = {SENDER_IS_APP_MARKER: True}

        await transport.send_message(
            transport_room_id,
            "deploy finished",
            sender_name="ci",
            metered=True,
            extra_content=marker,
        )
        await transport.send_media(
            transport_room_id,
            "switch-media://log",
            "build.log",
            "text/plain",
            3,
            sender_name="ci",
            metered=True,
            msgtype="m.file",
            extra_content=marker,
        )

        assert [m.sender_is_app for m in recorder.seen] == [True, True]
        assert [m.has_attachment for m in recorder.seen] == [False, True]

    async def test_a_reply_in_a_thread_says_so(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        recorder = _Recorder()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            message_observer=recorder,
        )

        root = await transport.send_message(
            transport_room_id, "root", sender_name="a", metered=True
        )
        await transport.send_message(
            transport_room_id,
            "reply",
            sender_name="a",
            metered=True,
            thread_root_id=root.event_id,
        )

        assert [m.in_thread for m in recorder.seen] == [False, True]

    async def test_what_switch_posts_on_someones_behalf_is_not_observed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        recorder = _Recorder()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            message_observer=recorder,
        )

        await transport.send_message(
            transport_room_id, "unavailable", sender_name="a", metered=False
        )
        await transport.send_event(
            transport_room_id, "com.switch.report.tool_call", {"tool": "Bash"}
        )

        assert recorder.seen == []

    async def test_a_post_with_several_files_is_one_message(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        recorder = _Recorder()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            message_observer=recorder,
        )

        for index in range(3):
            await transport.send_media(
                transport_room_id,
                f"blob://{index}",
                f"file-{index}.txt",
                "text/plain",
                10,
                sender_name="a",
                msgtype="m.file",
                metered=True,
                group={"id": "g1", "index": index, "total": 3},
            )

        assert len(recorder.seen) == 1
        assert recorder.seen[0].has_attachment is True

    async def test_an_observer_that_raises_does_not_unsend_the_message(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The row is committed before the observer hears of it, so a failure
        there must not tell the sender its message was lost: the retry would
        post it twice. Caught, so it is counted, and logged once rather than
        once per message."""

        class _Broken:
            def observe(self, message: ParticipantMessage) -> None:
                raise RuntimeError("observer bug")

        registry = MetricsRegistry()
        install(registry)
        monkeypatch.setattr(
            observer_module, "_observer_failures", WarningThrottle(60.0)
        )
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            message_observer=_Broken(),
        )

        try:
            with caplog.at_level("ERROR"):
                results = [
                    await transport.send_message(
                        transport_room_id, body, sender_name="a", metered=True
                    )
                    for body in ("still sent", "and this")
                ]
            failures = next(
                p
                for p in registry.collect()
                if p.name == "switch.messages.observer_failures"
            )
        finally:
            uninstall()

        assert all(result.event_id for result in results)
        async with session_factory() as session:
            stored = await session.scalars(
                select(Message).where(Message.room_id == room_id).order_by(Message.seq)
            )
            assert [m.body for m in stored] == ["still sent", "and this"]
        assert failures.numbers[0].value == 2.0
        assert (
            len(
                [
                    r
                    for r in caplog.records
                    if "Message observer failed" in r.getMessage()
                ]
            )
            == 1
        )


class TestSending:
    async def test_a_message_becomes_a_row(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            room_id, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        result = await transport.send_message(
            transport_room_id,
            "hello",
            sender_name="agent one",
            metered=True,
        )

        async with session_factory() as session:
            message = await MessageStore().get_by_transport_event_id(
                session, result.event_id
            )

        assert message is not None
        assert message.room_id == room_id
        assert message.body == "hello"
        assert message.msgtype == "m.text"
        assert message.event_type == "m.room.message"
        assert message.sender_client_id == client_id
        assert message.sender_id == user_id
        # The id the caller got back is the row's, so a caller that quotes it
        # in a reply or a thread is naming something that exists.
        assert message.transport_event_id == result.event_id
        assert result.content["body"] == "hello"

    async def test_the_room_orders_its_sends(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        first = await transport.send_message(
            transport_room_id,
            "one",
            sender_name="agent one",
            metered=True,
        )
        second = await transport.send_message(
            transport_room_id,
            "two",
            sender_name="agent one",
            metered=True,
        )

        async with session_factory() as session:
            store = MessageStore()
            a = await store.get_by_transport_event_id(session, first.event_id)
            b = await store.get_by_transport_event_id(session, second.event_id)

        assert a is not None and b is not None
        assert b.seq > a.seq

    async def test_a_threaded_reply_records_its_root(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        result = await transport.send_message(
            transport_room_id,
            "in the thread",
            sender_name="agent one",
            thread_root_id="root-1",
            metered=True,
        )

        async with session_factory() as session:
            message = await MessageStore().get_by_transport_event_id(
                session, result.event_id
            )

        assert message is not None
        assert message.thread_root_event_id == "root-1"

    async def test_media_records_the_file_beside_the_message(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        result = await transport.send_media(
            transport_room_id,
            "blob://1",
            "report.pdf",
            "application/pdf",
            2048,
            sender_name="agent one",
            msgtype="m.file",
            caption="the report",
            metered=True,
        )

        async with session_factory() as session:
            store = MessageStore()
            message = await store.get_by_transport_event_id(session, result.event_id)
            assert message is not None
            attachments = await store.get_attachments(session, message.id)

        # The caption is the body, per the rich-media-caption convention, and
        # the real filename travels on the attachment.
        assert message.body == "the report"
        assert len(attachments) == 1
        assert attachments[0].uri == "blob://1"
        assert attachments[0].filename == "report.pdf"
        assert attachments[0].mimetype == "application/pdf"
        assert attachments[0].size == 2048

    async def test_a_custom_event_is_stored_whole(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A report is not conversation, but it still has to reach its
        handler, and here the row is the only way it can."""
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        result = await transport.send_event(
            transport_room_id, "com.switch.report.tool_call", {"tool_id": "Bash"}
        )

        async with session_factory() as session:
            message = await MessageStore().get_by_transport_event_id(
                session, result.event_id
            )

        assert message is not None
        assert message.event_type == "com.switch.report.tool_call"
        assert message.content == {"tool_id": "Bash"}
        assert message.body is None

    async def test_ephemeral_state_is_announced_and_not_stored(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Presence has no history worth keeping: the next value replaces it,
        and a row would put it in the room's order for nobody to read."""
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        result = await transport.send_event(
            transport_room_id, "com.switch.agent.runtime_state", {"state": "working"}
        )

        async with session_factory() as session:
            message = await MessageStore().get_by_transport_event_id(
                session, result.event_id
            )

        assert message is None
        assert result.event_id

    async def test_sending_to_a_room_switch_does_not_know_fails(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        transport = _transport(session_factory, client_id="c", user_id="@a:test")
        with pytest.raises(TransportError):
            await transport.send_message(
                "!nowhere:test",
                "hello",
                sender_name="agent one",
                metered=True,
            )


class TestRooms:
    async def test_joining_is_a_membership_row_and_is_idempotent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        assert await transport.join_room(transport_room_id) is True
        assert await transport.join_room(transport_room_id) is True
        assert await transport.joined_rooms() == [transport_room_id]

    async def test_a_client_in_no_rooms_is_in_no_rooms(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, _, client_id, user_id = await _make_room(session)
            await session.commit()

        transport = _transport(session_factory, client_id=client_id, user_id=user_id)
        assert await transport.joined_rooms() == []


class TestMedia:
    """`media_blobs` is scoped, so a blob is written into the uploading
    client's tenant — the one the transport was built with, which is what
    keeps a blob out of a tenant nobody chose. That the tenant is the
    client's own is `TestATransportActsInItsClientsTenant`'s business; here
    it is simply the tenant these rows are expected in."""

    async def test_bytes_go_in_and_come_back(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        transport = _transport(session_factory, client_id="c", user_id="@a:test")

        uploaded = await transport.upload_media(b"file contents", "text/plain", "a.txt")
        downloaded = await transport.download_media(uploaded.uri)

        assert downloaded.body == b"file contents"
        assert downloaded.content_type == "text/plain"
        assert downloaded.filename == "a.txt"

    async def test_two_uploads_of_the_same_bytes_are_two_handles(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Deduplicating would make one sender's delete another's data loss."""
        transport = _transport(session_factory, client_id="c", user_id="@a:test")

        first = await transport.upload_media(b"same", "text/plain", "a.txt")
        second = await transport.upload_media(b"same", "text/plain", "a.txt")

        assert first.uri != second.uri

    async def test_a_handle_with_nothing_behind_it_raises(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """An empty file is a worse answer than an error: the reader cannot
        tell it apart from a file that was genuinely empty.

        The client row matters here more than it looks: without it the
        transport raises `TransportError` for having no tenant, and this test
        would pass for entirely the wrong reason.
        """
        transport = _transport(session_factory, client_id="c", user_id="@a:test")

        with pytest.raises(TransportError, match="No media stored under"):
            await transport.download_media("switch-media://nothing")

    def test_a_transport_cannot_be_built_without_a_tenant(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The fail-loud half of the same rule, moved to construction.

        A blob has to name a tenant, and the alternatives to being told which
        one — whatever is ambient, or tenant zero — are both a write into a
        real customer's data that nobody chose. So `tenant_id` is a required
        argument rather than something derived on the first write: a caller
        that has not got one cannot build the transport at all, which is a
        failure at wiring time instead of a wrong row at run time.
        """
        with pytest.raises(TypeError):
            PostgresTransport(  # type: ignore[call-arg]
                user_id="@a:test",
                client_id="ghost",
                display_name="agent one",
                actor_role="agent",
                session_factory=session_factory,
                room_store=RoomStore(),
                message_store=MessageStore(),
                usage_store=UsageStore(),
                media_store=MediaStore(),
                listener=_FakeListener(),
                invites=InviteBus(),
                ephemeral=EphemeralBus.local_only(),
                room_cache=_room_cache(session_factory),
                message_observer=IgnoreParticipantMessages(),
                router=router_on(session_factory),
                extra_rooms=ExtraRooms(0),
            )


class TestWhatIsNotBuiltYet:
    async def test_history_refuses_rather_than_answering_from_the_wrong_place(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The read path queries these rows directly; the only callers of this
        method are the walkers that compare a bus against them."""
        transport = _transport(session_factory, client_id="c", user_id="@a:test")
        with pytest.raises(NotImplementedError):
            await transport.read_history("!r:test", start=None, limit=10)


class TestReceiving:
    """What a woken transport hands to its handlers.

    Delivery is driven by the announcement the database makes on every insert;
    a fake listener stands in for it so these tests are about the cursor and
    the conversion rather than about the trigger, which has its own.
    """

    async def _receiving(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> tuple[PostgresTransport, _FakeListener, _Received, str, str]:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        listener = _FakeListener()
        received = _Received()
        transport = _transport(
            session_factory, client_id=client_id, user_id=user_id, listener=listener
        )
        transport.register_handlers(received.handlers())
        await transport.join_room(transport_room_id)
        task = asyncio.create_task(transport.receive_forever(FromHead(MessageStore())))
        self._tasks.append((task, transport))
        await _watched_room(transport)
        return transport, listener, received, transport_room_id, user_id

    @pytest.fixture(autouse=True)
    def _cleanup(self) -> Iterator[None]:
        self._tasks: list[tuple[asyncio.Task, PostgresTransport]] = []
        yield
        for task, _ in self._tasks:
            task.cancel()

    async def test_a_message_arrives_as_a_message(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        transport, listener, received, room, _ = await self._receiving(session_factory)

        sent = await transport.send_message(
            room, "hello", sender_name="agent one", metered=True
        )
        await listener.announce(await _watched_room(transport))

        assert len(received.events) == 1
        event = received.events[0]
        assert isinstance(event, InboundMessage)
        assert event.event_id == sent.event_id
        assert event.body == "hello"
        # The room a handler is given is the transport-side id it knows, not
        # the internal one the listener announces.
        assert event.room_id == room

    async def test_a_row_nobody_announced_is_found_by_the_recheck(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The process that writes a row announces it after its commit, and
        one that died between the two announced nothing: the reader asks
        which of its rooms moved past where it read."""
        monkeypatch.setattr(postgres_module, "RECHECK_SECONDS", 0.05)
        transport, _, received, room, _ = await self._receiving(session_factory)

        sent = await transport.send_message(
            room, "never announced", sender_name="agent one", metered=True
        )
        async with asyncio.timeout(10):
            while not received.events:
                await asyncio.sleep(0.01)

        assert [event.event_id for event in received.events] == [sent.event_id]  # type: ignore[attr-defined]

    async def test_a_reader_of_some_types_is_rechecked_for_those_only(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Switch's own reader's cursor moves only with command rows, so the
        rows of every other type past it must not wake it at every check."""
        monkeypatch.setattr(postgres_module, "RECHECK_SECONDS", 0.02)
        async with session_factory() as session:
            _, room, client_id, user_id = await _make_room(session)
            await session.commit()
        received = _Received()
        reader = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            listener=_FakeListener(),
        )
        reader.register_handlers(received.handlers())
        await reader.join_room(room)
        task = asyncio.create_task(
            reader.receive_forever(
                FromHead(MessageStore()),
                row_types=frozenset({"com.switch.command"}),
            )
        )
        self._tasks.append((task, reader))
        await _watched_room(reader)
        woken: list[str] = []
        mark = reader._mark_pending

        def counting(room_id: str) -> None:
            woken.append(room_id)
            mark(room_id)

        reader._mark_pending = counting  # type: ignore[method-assign]

        await reader.send_message(room, "chat", sender_name="a", metered=True)
        await asyncio.sleep(0.2)
        assert woken == []

        sent = await reader.send_event(
            room,
            "com.switch.command",
            {"command": "help", "args": "", "user_id": user_id, "user_name": "a"},
        )
        async with asyncio.timeout(10):
            while not received.events:
                await asyncio.sleep(0.01)

        assert [event.event_id for event in received.events] == [sent.event_id]  # type: ignore[attr-defined]

    async def test_a_reader_of_some_types_is_handed_only_those(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Switch's own reader acts on command rows only, and was handed every
        row of every room to find them."""
        async with session_factory() as session:
            _, room, client_id, user_id = await _make_room(session)
            await session.commit()
        listener = _FakeListener()
        received = _Received()
        reader = _transport(
            session_factory, client_id=client_id, user_id=user_id, listener=listener
        )
        reader.register_handlers(received.handlers())
        await reader.join_room(room)
        commands = frozenset({"com.switch.command"})
        task = asyncio.create_task(
            reader.receive_forever(FromHead(MessageStore()), row_types=commands)
        )
        self._tasks.append((task, reader))
        switch_room_id = await _watched_room(reader)
        assert listener.types[switch_room_id] == commands

        await reader.send_message(room, "before", sender_name="a", metered=True)
        sent = await reader.send_event(
            room,
            "com.switch.command",
            {"command": "help", "args": "", "user_id": user_id, "user_name": "a"},
        )
        await reader.send_message(room, "after", sender_name="a", metered=True)
        await listener.announce(switch_room_id)

        assert [event.event_id for event in received.events] == [sent.event_id]  # type: ignore[attr-defined]
        assert isinstance(received.events[0], InboundCustomEvent)

    async def test_the_cursor_starts_at_the_head_and_does_not_repeat(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A restart is not a replay.

        Everything before this transport started receiving is already someone
        else's problem — a delivery cursor's — and redelivering it would be
        indistinguishable to a reader from it being said again.
        """
        async with session_factory() as session:
            _, room, client_id, user_id = await _make_room(session)
            await session.commit()

        listener = _FakeListener()
        writer = _transport(session_factory, client_id=client_id, user_id=user_id)
        await writer.send_message(
            room, "said before anyone listened", sender_name="a", metered=True
        )

        received = _Received()
        reader = _transport(
            session_factory, client_id=client_id, user_id=user_id, listener=listener
        )
        reader.register_handlers(received.handlers())
        await reader.join_room(room)
        task = asyncio.create_task(reader.receive_forever(FromHead(MessageStore())))
        self._tasks.append((task, reader))
        switch_room_id = await _watched_room(reader)
        await listener.announce(switch_room_id)
        assert received.events == []

        await writer.send_message(room, "said after", sender_name="a", metered=True)
        await listener.announce(switch_room_id)
        await listener.announce(switch_room_id)

        bodies = [event.body for event in received.events]
        assert bodies == ["said after"]

    async def test_a_file_arrives_as_media(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        transport, listener, received, room, _ = await self._receiving(session_factory)

        await transport.send_media(
            room,
            "blob://7",
            "notes.txt",
            "text/plain",
            12,
            sender_name="agent one",
            msgtype="m.file",
            metered=True,
        )
        await listener.announce(await _watched_room(transport))

        event = received.events[0]
        assert isinstance(event, InboundMedia)
        assert event.uri == "blob://7"
        assert event.filename == "notes.txt"
        assert event.mimetype == "text/plain"
        assert event.size == 12

    async def test_a_custom_event_arrives_as_one(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        transport, listener, received, room, _ = await self._receiving(session_factory)

        await transport.send_event(room, "com.switch.command", {"command": "roles"})
        await listener.announce(await _watched_room(transport))

        event = received.events[0]
        assert isinstance(event, InboundCustomEvent)
        assert event.event_type == "com.switch.command"
        assert event.content == {"command": "roles"}

    async def test_an_arrival_is_delivered_to_the_members_watching(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Joining writes the arrival, so the room learns about it the same way
        it learns about anything else: a row it has not read yet."""
        transport, listener, received, room, _ = await self._receiving(session_factory)

        async with session_factory() as session:
            newcomer = Client(
                transport_user_id=f"@later-{uuid.uuid4().hex[:8]}:test",
                display_name="the newcomer",
                type="agent",
            )
            session.add(newcomer)
            await session.commit()
            newcomer_id, newcomer_mxid = newcomer.id, newcomer.transport_user_id

        joiner = _transport(
            session_factory, client_id=newcomer_id, user_id=newcomer_mxid
        )
        joiner.display_name = "the newcomer"
        await joiner.join_room(room)
        await listener.announce(await _watched_room(transport))

        event = received.events[0]
        assert isinstance(event, InboundMembership)
        assert event.state_key == newcomer_mxid
        assert event.membership == "join"
        assert event.display_name == "the newcomer"


class TestPresence:
    """Events that are announced and never stored still have to arrive.

    Dropping the row dropped the delivery with it: runtime state was recorded
    in its own table and reached nobody, so an agent going busy stopped showing
    up on a bridged channel. The value travels on the announcement, because
    there is no row for a reader to go and fetch.
    """

    @pytest.fixture(autouse=True)
    def _cleanup(self) -> Iterator[None]:
        self._tasks: list[asyncio.Task] = []
        yield
        for task in self._tasks:
            task.cancel()

    async def test_presence_reaches_the_other_clients_watching_the_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, room, client_id, user_id = await _make_room(session)
            await session.commit()

        ephemeral = EphemeralBus.local_only()
        received = _Received()
        watcher = _transport(
            session_factory, client_id=client_id, user_id=user_id, ephemeral=ephemeral
        )
        watcher.register_handlers(received.handlers())
        await watcher.join_room(room)
        self._tasks.append(
            asyncio.create_task(watcher.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(watcher)

        sender = _transport(
            session_factory, client_id=client_id, user_id=user_id, ephemeral=ephemeral
        )
        await sender.send_event(
            room, "com.switch.agent.runtime_state", {"state": "working"}
        )

        assert len(received.events) == 1
        event = received.events[0]
        assert isinstance(event, InboundCustomEvent)
        assert event.event_type == "com.switch.agent.runtime_state"
        assert event.content == {"state": "working"}
        # The room a handler is given is the transport-side id, as for a row.
        assert event.room_id == room

    async def test_presence_in_another_room_is_not_delivered(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, room, client_id, user_id = await _make_room(session)
            _, elsewhere, other_client_id, other_user_id = await _make_room(session)
            await session.commit()

        ephemeral = EphemeralBus.local_only()
        received = _Received()
        watcher = _transport(
            session_factory, client_id=client_id, user_id=user_id, ephemeral=ephemeral
        )
        watcher.register_handlers(received.handlers())
        await watcher.join_room(room)
        self._tasks.append(
            asyncio.create_task(watcher.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(watcher)

        sender = _transport(
            session_factory,
            client_id=other_client_id,
            user_id=other_user_id,
            ephemeral=ephemeral,
        )
        await sender.send_event(
            elsewhere, "com.switch.agent.runtime_state", {"state": "idle"}
        )

        assert received.events == []

    async def test_a_client_that_stopped_receiving_is_no_longer_told(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Presence is delivered live, so a closed client must leave the bus —
        otherwise it holds a handler for a room nobody is reading."""
        async with session_factory() as session:
            _, room, client_id, user_id = await _make_room(session)
            await session.commit()

        ephemeral = EphemeralBus.local_only()
        received = _Received()
        watcher = _transport(
            session_factory, client_id=client_id, user_id=user_id, ephemeral=ephemeral
        )
        watcher.register_handlers(received.handlers())
        await watcher.join_room(room)
        task = asyncio.create_task(watcher.receive_forever(FromHead(MessageStore())))
        self._tasks.append(task)
        await _watched_room(watcher)
        await watcher.close()
        await task

        await watcher.send_event(
            room, "com.switch.agent.runtime_state", {"state": "idle"}
        )

        assert received.events == []


class TestOneClientCannotStallAnother:
    """The listener fans out to every subscriber from a single task.

    So whatever a waker awaits, every other client in the process waits for
    too — and a handler can be a bridge posting to Slack, which is a network
    call that sits in a rate limit for seconds. Under Matrix each client had
    its own sync loop and got this isolation for free; here it is built.
    """

    @pytest.fixture(autouse=True)
    def _cleanup(self) -> Iterator[None]:
        self._tasks: list[asyncio.Task] = []
        yield
        for task in self._tasks:
            task.cancel()

    async def test_being_woken_does_not_deliver_on_the_caller_s_time(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, room, client_id, user_id = await _make_room(session)
            await session.commit()

        listener = _FakeListener()
        received = _Received()
        transport = _transport(
            session_factory, client_id=client_id, user_id=user_id, listener=listener
        )
        transport.register_handlers(received.handlers())
        await transport.join_room(room)
        self._tasks.append(
            asyncio.create_task(transport.receive_forever(FromHead(MessageStore())))
        )
        switch_room_id = await _watched_room(transport)

        await transport.send_message(
            room, "hello", sender_name="agent one", metered=True
        )
        # The waker itself, rather than the fake's announce, which waits for
        # the reading it provokes.
        await transport._on_room_advanced(switch_room_id)

        assert received.events == []
        assert list(transport._pending) == [switch_room_id]

        await _settled(transport)
        assert [event.body for event in received.events] == ["hello"]

    async def test_rooms_that_moved_while_it_was_busy_are_read_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Coalescing is what keeps the loop serial without falling behind:
        a room announced three times is still one read, and running those
        concurrently would deliver the same rows three times."""
        async with session_factory() as session:
            _, room, client_id, user_id = await _make_room(session)
            await session.commit()

        listener = _FakeListener()
        received = _Received()
        transport = _transport(
            session_factory, client_id=client_id, user_id=user_id, listener=listener
        )
        transport.register_handlers(received.handlers())
        await transport.join_room(room)
        self._tasks.append(
            asyncio.create_task(transport.receive_forever(FromHead(MessageStore())))
        )
        switch_room_id = await _watched_room(transport)

        await transport.send_message(
            room, "hello", sender_name="agent one", metered=True
        )
        await transport._on_room_advanced(switch_room_id)
        await transport._on_room_advanced(switch_room_id)
        await transport._on_room_advanced(switch_room_id)
        await _settled(transport)

        assert [event.body for event in received.events] == ["hello"]


class TestOneRoomCannotStallAnother:
    """A client may be handed several of its rooms at once, each in order.

    A bridge posts every room of its workspace through one client, and a
    channel the platform is slow with, or throttling, would otherwise hold up
    every other channel behind it.
    """

    @pytest.fixture(autouse=True)
    def _cleanup(self) -> Iterator[None]:
        self._tasks: list[asyncio.Task] = []
        yield
        for task in self._tasks:
            task.cancel()

    async def _reading(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        rooms: int,
        rooms_at_once: int,
        on_message: object,
        extra_rooms: ExtraRooms | None = None,
    ) -> tuple[PostgresTransport, list[str]]:
        """A client in `rooms` rooms, receiving. Returns it and its rooms'
        transport ids, in the order made."""
        async with session_factory() as session:
            made = [await _make_room(session) for _ in range(rooms)]
            await session.commit()
        _, _, client_id, user_id = made[0]
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            extra_rooms=extra_rooms,
        )
        transport.register_handlers(_Received().handlers(on_message=on_message))
        for _, room, _, _ in made:
            await transport.join_room(room)
        self._tasks.append(
            asyncio.create_task(
                transport.receive_forever(
                    FromHead(MessageStore()), rooms_at_once=rooms_at_once
                )
            )
        )
        async with asyncio.timeout(5):
            while len(transport._cursors) < rooms:
                await asyncio.sleep(0.01)
        await _settled(transport)
        return transport, [room for _, room, _, _ in made]

    @staticmethod
    async def _wake(transport: PostgresTransport, room: str) -> None:
        for switch_room_id, transport_room_id in transport._watching.items():
            if transport_room_id == room:
                await transport._on_room_advanced(switch_room_id)

    async def test_a_room_stuck_in_its_handler_does_not_hold_up_another(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        stuck = asyncio.Event()
        handed: list[str] = []

        async def on_message(room: RoomRef, event: InboundMessage) -> None:
            if event.body == "held up":
                await stuck.wait()
            handed.append(event.body)

        transport, (slow, other) = await self._reading(
            session_factory, rooms=2, rooms_at_once=2, on_message=on_message
        )
        await transport.send_message(slow, "held up", sender_name="a", metered=False)
        await transport.send_message(other, "on time", sender_name="a", metered=False)
        await self._wake(transport, slow)
        await self._wake(transport, other)

        async with asyncio.timeout(5):
            while "on time" not in handed:
                await asyncio.sleep(0.01)
        assert handed == ["on time"]

        stuck.set()
        await _settled(transport)
        assert handed == ["on time", "held up"]

    async def test_each_room_is_handed_its_rows_in_order_and_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Woken again and again while it is being read, a room is still read
        by one pass at a time, and never more rooms at once than allowed."""
        handed: dict[str, list[str]] = {}
        in_room: dict[str, int] = {}
        widest = {"rooms": 0, "in_one_room": 0}
        # Nothing is handed over until two rooms are in hand at once, which a
        # client taking its rooms one at a time never gets to.
        two_at_once = asyncio.Event()

        async def on_message(room: RoomRef, event: InboundMessage) -> None:
            in_room[room.room_id] = in_room.get(room.room_id, 0) + 1
            widest["in_one_room"] = max(widest["in_one_room"], in_room[room.room_id])
            in_hand = sum(1 for n in in_room.values() if n)
            widest["rooms"] = max(widest["rooms"], in_hand)
            if in_hand >= 2:
                two_at_once.set()
            await asyncio.wait_for(two_at_once.wait(), 5)
            await asyncio.sleep(0.002)
            handed.setdefault(room.room_id, []).append(event.body)
            in_room[room.room_id] -= 1

        transport, rooms = await self._reading(
            session_factory, rooms=3, rooms_at_once=2, on_message=on_message
        )
        said = {room: [f"{room} {n}" for n in range(12)] for room in rooms}
        for n in range(12):
            for room in rooms:
                await transport.send_message(
                    room, said[room][n], sender_name="a", metered=False
                )
        for _ in range(3):
            for room in rooms:
                await self._wake(transport, room)
            await asyncio.sleep(0.005)
        await _settled(transport)

        assert handed == said
        assert widest == {"rooms": 2, "in_one_room": 1}

    async def test_clients_of_one_process_share_one_cap_on_extra_rooms(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Two bridges each allowed two rooms at once, in a process that
        allows one room beyond each client's first: three rooms in hand, not
        four, until the one holding the place gives it back."""
        shared = ExtraRooms(1)
        gates: dict[str, asyncio.Event] = {}
        in_hand: dict[str, str] = {}

        async def on_message(room: RoomRef, event: InboundMessage) -> None:
            in_hand[room.room_id] = event.body
            await gates[room.room_id].wait()

        first, first_rooms = await self._reading(
            session_factory,
            rooms=2,
            rooms_at_once=2,
            on_message=on_message,
            extra_rooms=shared,
        )
        second, second_rooms = await self._reading(
            session_factory,
            rooms=2,
            rooms_at_once=2,
            on_message=on_message,
            extra_rooms=shared,
        )
        for transport, rooms in ((first, first_rooms), (second, second_rooms)):
            for room in rooms:
                gates[room] = asyncio.Event()
                await transport.send_message(room, room, sender_name="a", metered=False)
        for transport, rooms in ((first, first_rooms), (second, second_rooms)):
            for room in rooms:
                await self._wake(transport, room)

        async with asyncio.timeout(5):
            while len(in_hand) < 3:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        assert len(in_hand) == 3
        wide = first if len(first._draining) == 2 else second
        assert {len(first._draining), len(second._draining)} == {1, 2}

        # The wider client's rooms end, and its place goes to the other.
        for room in wide._draining.copy():
            gates[wide._watching[room]].set()
        async with asyncio.timeout(5):
            while len(in_hand) < 4:
                await asyncio.sleep(0.01)

        for gate in gates.values():
            gate.set()
        await _settled(first)
        await _settled(second)
        assert sorted(in_hand) == sorted(first_rooms + second_rooms)

    async def test_a_deferral_does_not_rewind_a_subscription_made_since(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The room is dropped and put back while the handler runs, the new
        subscription starting at the very row in hand. The old subscription's
        deferral is not the new one's to act on: the row is not handed over
        again."""
        tried: list[str] = []
        reading: dict[str, PostgresTransport] = {}

        async def on_message(room: RoomRef, event: InboundMessage) -> None:
            tried.append(event.body)
            if tried == ["one"]:
                transport = reading["transport"]
                (room_id,) = list(transport._watching)
                joined_at = transport._joined_at[room_id]
                seq = transport._cursors[room_id]
                transport._release_claim(room_id, room.room_id)
                transport._watching[room_id] = room.room_id
                transport._subscribe_room(room_id, room.room_id, seq, joined_at)
                raise DeliveryDeferred(0.05)

        transport, (room,) = await self._reading(
            session_factory, rooms=1, rooms_at_once=2, on_message=on_message
        )
        reading["transport"] = transport
        await transport.send_message(room, "one", sender_name="a", metered=False)
        await self._wake(transport, room)
        await _settled(transport)
        await asyncio.sleep(0.3)  # past the deferral's delay
        await _settled(transport)
        await transport.send_message(room, "two", sender_name="a", metered=False)
        await self._wake(transport, room)
        await _settled(transport)

        assert tried == ["one", "two"]

    async def test_a_deferred_row_is_handed_over_again_ahead_of_later_ones(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        tried: list[str] = []
        handed: list[str] = []

        async def on_message(room: RoomRef, event: InboundMessage) -> None:
            tried.append(event.body)
            if tried == ["one"]:
                raise DeliveryDeferred(0.5)
            handed.append(event.body)

        transport, (room,) = await self._reading(
            session_factory, rooms=1, rooms_at_once=2, on_message=on_message
        )
        await transport.send_message(room, "one", sender_name="a", metered=False)
        await self._wake(transport, room)
        await _settled(transport)
        assert (tried, handed) == (["one"], [])

        # Woken before the delay is up, the room is left alone: reading it
        # now would only be refused again.
        await transport.send_message(room, "two", sender_name="a", metered=False)
        await self._wake(transport, room)
        assert not transport._pending
        await _settled(transport)
        assert (tried, handed) == (["one"], [])

        async with asyncio.timeout(5):
            while len(handed) < 2:
                await asyncio.sleep(0.01)
        assert tried == ["one", "one", "two"]
        assert handed == ["one", "two"]


class TestJoiningARoomAlreadyRecorded:
    """Membership and subscription are two facts now.

    The homeserver's join *was* what a sync loop delivered, so one implied the
    other. A `client_rooms` row can be written by something other than this
    client, and a join that returned early on finding one would leave a
    running client a member of a room it never reads.
    """

    @pytest.fixture(autouse=True)
    def _cleanup(self) -> Iterator[None]:
        self._tasks: list[asyncio.Task] = []
        yield
        for task in self._tasks:
            task.cancel()

    async def test_it_starts_watching_and_writes_no_second_arrival(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            switch_room_id, room, client_id, user_id = await _make_room(session)
            elsewhere_id, elsewhere, _, _ = await _make_room(session)
            await session.commit()

        listener = _FakeListener()
        received = _Received()
        transport = _transport(
            session_factory, client_id=client_id, user_id=user_id, listener=listener
        )
        transport.register_handlers(received.handlers())
        await transport.join_room(room)
        self._tasks.append(
            asyncio.create_task(transport.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(transport)

        # Somebody else records the membership — what a moderation invite does
        # when nothing is listening for this client.
        async with session_factory() as session:
            await RoomStore().add_client(session, client_id, elsewhere_id)
            await session.commit()

        assert await transport.join_room(elsewhere) is True
        # Joining again must not announce a second arrival to the room.
        assert await transport.join_room(elsewhere) is True

        assert elsewhere_id in transport._watching
        async with session_factory() as session:
            rows = await MessageStore().list_for_room(
                session, elsewhere_id, after_seq=0, limit=10
            )
        assert rows == []


class TestHearingYourOwnArrival:
    """A client learns it joined by being told, as it always did.

    The homeserver turned a join into an event and delivered it to everyone —
    including the client it was about, down its own connection — and code
    downstream (the greeting an agent posts on entering a room) fired on
    receiving it. Writing the row and then watching from the head steps over
    it: the room hears the arrival and the arriving client does not.
    """

    @pytest.fixture(autouse=True)
    def _cleanup(self) -> Iterator[None]:
        self._tasks: list[asyncio.Task] = []
        yield
        for task in self._tasks:
            task.cancel()

    async def test_joining_while_receiving_delivers_the_join_to_itself(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            _, room, client_id, user_id = await _make_room(session)
            _, later, _, _ = await _make_room(session)
            await session.commit()

        listener = _FakeListener()
        received = _Received()
        transport = _transport(
            session_factory, client_id=client_id, user_id=user_id, listener=listener
        )
        transport.register_handlers(received.handlers())
        await transport.join_room(room)
        self._tasks.append(
            asyncio.create_task(transport.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(transport)

        await transport.join_room(later)
        await _settled(transport)

        assert len(received.events) == 1
        event = received.events[0]
        assert isinstance(event, InboundMembership)
        assert event.state_key == user_id
        assert event.membership == "join"
        assert event.room_id == later

    async def test_it_hears_the_join_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The cursor starts just below the arrival, not at the room's start:
        a client joining a room with history must not be handed all of it."""
        async with session_factory() as session:
            _, room, client_id, user_id = await _make_room(session)
            _, later, other_id, other_user = await _make_room(session)
            await session.commit()

        talker = _transport(session_factory, client_id=other_id, user_id=other_user)
        await talker.join_room(later)
        await talker.send_message(
            later, "said before anyone joined", sender_name="a", metered=True
        )

        listener = _FakeListener()
        received = _Received()
        transport = _transport(
            session_factory, client_id=client_id, user_id=user_id, listener=listener
        )
        transport.register_handlers(received.handlers())
        await transport.join_room(room)
        self._tasks.append(
            asyncio.create_task(transport.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(transport)

        await transport.join_room(later)
        await _settled(transport)
        await _settled(transport)

        kinds = [type(event) for event in received.events]
        assert kinds == [InboundMembership]


class TestDeliveryBindsTheRoomsTenant:
    """One delivery pass (`_drain_room`) is the transport's own unit of work
    for one room, and CHOO-2623 makes it bind that room's tenant — not
    something cached once on the transport or the client, since either can
    act for rooms in different tenants over its life."""

    @pytest.fixture(autouse=True)
    def _cleanup(self) -> Iterator[None]:
        self._tasks: list[asyncio.Task] = []
        yield
        for task in self._tasks:
            task.cancel()

    @pytest.mark.no_ambient_tenant
    async def test_a_delivery_binds_the_room_s_own_tenant(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
        async with session_factory() as session:
            session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
            await session.flush()
            suffix = uuid.uuid4().hex[:8]
            client = Client(
                tenant_id=tenant_id,
                transport_user_id=f"@agent-{suffix}:test",
                display_name="agent one",
                type="agent",
            )
            session.add(client)
            room = Room(
                tenant_id=tenant_id,
                transport_room_id=f"!room-{suffix}:test",
                name="a room",
                description="",
            )
            session.add(room)
            await session.commit()
            transport_room_id = room.transport_room_id
            client_id, user_id = client.id, client.transport_user_id

        seen: list[str | None] = []
        original = MessageStore.list_for_room

        async def _spy(self, session, room_id, **kwargs):
            seen.append(current_tenant_id())
            return await original(self, session, room_id, **kwargs)

        monkeypatch.setattr(MessageStore, "list_for_room", _spy)

        listener = _FakeListener()
        received = _Received()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            tenant_id=tenant_id,
            listener=listener,
        )
        transport.register_handlers(received.handlers())
        await transport.join_room(transport_room_id)
        self._tasks.append(
            asyncio.create_task(transport.receive_forever(FromHead(MessageStore())))
        )
        switch_room_id = await _watched_room(transport)

        await transport.send_message(
            transport_room_id,
            "hello",
            sender_name="agent one",
            metered=True,
        )
        await listener.announce(switch_room_id)

        assert [type(e) for e in received.events] == [InboundMessage]
        assert seen, "the delivery loop never read the room"
        assert all(tenant == tenant_id for tenant in seen)
        # Bound only for the read itself, not left dangling on the process.
        assert current_tenant_id() is None


class TestATransportActsInItsClientsTenant:
    """A transport's tenant is its client's, carried and never inherited.

    Its task binds nothing: `ClientLifecycleService` unbinds before running a
    client, so anything the transport did under an *inherited* tenant would be
    doing it under the tenant of whoever happened to create the task — boot, a
    gateway request, or the inbound bridge message that minted a human actor
    mid-conversation. That is still the failure this class exists to prevent.
    What changed with the restricted runtime role is where the right answer
    comes from.

    It used to come from nowhere: `joined_rooms` and the room resolution ran
    with nothing bound, on the reasoning that a tenant over those reads could
    only be a guess and a guess returns a silent subset. Under a role the
    policies apply to, nothing bound returns a silent *empty* — so "unscoped"
    stopped being the safe answer and became the worst one. The tenant now
    comes from the client's own `clients` row, handed to the transport when it
    is built, which is exact rather than a guess: `client_rooms` and `messages`
    both carry composite foreign keys through `tenant_id`, so a client cannot
    be a member of, or a sender in, a room outside its own tenant.
    `test_the_schema_forbids_a_client_row_in_another_tenants_room` below is
    what that rests on.

    That the value really is the client row's, rather than something a caller
    invented, is the factory's business and is pinned in
    `tests/switch_core/clients/test_client_tenant_plumbing.py`. What these
    tests pin is the other half: given it, the transport reads and writes
    under that tenant and never under whatever a caller had bound.
    """

    @pytest.fixture(autouse=True)
    def _cleanup(self) -> Iterator[None]:
        self._tasks: list[asyncio.Task] = []
        yield
        for task in self._tasks:
            task.cancel()

    async def test_the_room_list_is_read_under_the_clients_own_tenant(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`joined_rooms` decides, once, what this client will ever hear, so
        the tenant over that read has to be the right one — a wrong one
        returns fewer rooms with no error to say so, and the client is deaf in
        the rest forever.

        What this pins is that it is the *client's* tenant and not the
        caller's. The call is made from inside a `tenant_scope` for an
        unrelated tenant, standing in for a task that inherited one it has no
        business acting under, and the spy still sees the client's own.

        `test_a_read_under_the_wrong_tenant_would_have_returned_no_rooms_at_all`
        below is the other half: what the wrong answer costs, through the
        policies rather than inferred from the tenant this spy observed.
        """
        tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
        async with session_factory() as session:
            session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
            await session.flush()
            suffix = uuid.uuid4().hex[:8]
            client = Client(
                tenant_id=tenant_id,
                transport_user_id=f"@sys-{suffix}:test",
                display_name="admin",
                type="admin",
            )
            session.add(client)
            room = Room(
                tenant_id=tenant_id,
                transport_room_id=f"!room-{suffix}:test",
                name="a room",
                description="",
            )
            session.add(room)
            await session.flush()
            session.add(
                ClientRoom(tenant_id=tenant_id, client_id=client.id, room_id=room.id)
            )
            await session.commit()
            client_id, user_id = client.id, client.transport_user_id
            transport_room_id = room.transport_room_id

        seen: list[str | None] = []
        original = RoomStore.get_for_client

        async def _spy(self, session, client_id):  # type: ignore[no-untyped-def]
            seen.append(current_tenant_id())
            return await original(self, session, client_id)

        monkeypatch.setattr(RoomStore, "get_for_client", _spy)

        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        # Stands in for a task that inherited a tenant it has no business
        # acting under — a bridge restart, a human actor minted mid-conversation.
        with tenant_scope("some-other-tenant"):
            rooms = await transport.joined_rooms()

        assert rooms == [transport_room_id]
        assert seen == [tenant_id], (
            "joined_rooms read under the caller's tenant rather than the "
            "client's; under row-level security it would have returned none "
            "of this client's rooms and gone silent in all of them"
        )

    async def test_a_read_under_the_wrong_tenant_would_have_returned_no_rooms_at_all(
        self, rls_harness: RLSHarness
    ) -> None:
        """The same client and its one room, read through
        `RoomStore.get_for_client` — the exact method `joined_rooms` calls —
        but scoped to a tenant the client does not belong to. It comes back
        empty, through the policies, as the restricted role: that is what an
        inherited tenant costs, and why the transport derives its own from the
        client row rather than taking whatever the caller had.
        """
        tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
        other_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
        async with rls_harness.owner() as session:
            for t in (tenant_id, other_tenant):
                session.add(Tenant(id=t, slug=t, name=t))
            await session.flush()
            suffix = uuid.uuid4().hex[:8]
            client = Client(
                tenant_id=tenant_id,
                transport_user_id=f"@sys-{suffix}:test",
                display_name="admin",
                type="admin",
            )
            session.add(client)
            room = Room(
                tenant_id=tenant_id,
                transport_room_id=f"!room-{suffix}:test",
                name="a room",
                description="",
            )
            session.add(room)
            await session.flush()
            session.add(
                ClientRoom(tenant_id=tenant_id, client_id=client.id, room_id=room.id)
            )
            await session.commit()
            client_id = client.id

        async with tenant_session(rls_harness.restricted, other_tenant) as session:
            rooms = await RoomStore().get_for_client(session, client_id)

        assert rooms == [], (
            "a read scoped to a tenant this client does not belong to still "
            "returned its room — row-level security should have hidden it"
        )

    @pytest.mark.no_ambient_tenant
    async def test_each_room_is_delivered_under_the_clients_tenant(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two rooms, one transport, and every read of either under the
        client's tenant — with nothing bound around the loop that drives them.

        This test used to arrange the two rooms in *different* tenants, on the
        reading that a reused human actor could speak in both and that the
        transport's own tenant must therefore never decide how a room is read.
        That shape is not reachable: `client_rooms` and `messages` both key to
        `rooms` and to `clients` through `tenant_id`, so a client can be
        neither a member of nor a sender in a room outside its own tenant, and
        the old arrangement only stood up because it wrote the second room's
        message by hand and called the private `_watch` directly. What is left
        is the part that is real — the delivery loop binds a tenant per room
        rather than running on whatever the task inherited, which is nothing.
        """
        tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
        suffix = uuid.uuid4().hex[:8]
        async with session_factory() as session:
            session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
            await session.flush()
            human_actor = Client(
                tenant_id=tenant_id,
                transport_user_id=f"@human-actor-{suffix}:test",
                display_name="human actor",
                type="user",
            )
            session.add(human_actor)
            first = Room(
                tenant_id=tenant_id,
                transport_room_id=f"!a-{suffix}:test",
                name="room a",
                description="",
            )
            second = Room(
                tenant_id=tenant_id,
                transport_room_id=f"!b-{suffix}:test",
                name="room b",
                description="",
            )
            session.add_all([first, second])
            await session.commit()
            room_ids = {first.id: tenant_id, second.id: tenant_id}
            mxid_a, mxid_b = first.transport_room_id, second.transport_room_id
            client_id, user_id = human_actor.id, human_actor.transport_user_id

        seen: dict[str, list[str | None]] = {}
        original = MessageStore.list_for_room

        async def _spy(self, session, room_id, **kwargs):  # type: ignore[no-untyped-def]
            seen.setdefault(room_id, []).append(current_tenant_id())
            return await original(self, session, room_id, **kwargs)

        monkeypatch.setattr(MessageStore, "list_for_room", _spy)

        listener = _FakeListener()
        received = _Received()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            tenant_id=tenant_id,
            listener=listener,
        )
        transport.register_handlers(received.handlers())
        await transport.join_room(mxid_a)
        await transport.join_room(mxid_b)
        self._tasks.append(
            asyncio.create_task(transport.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(transport)

        await transport.send_message(
            mxid_a, "in a", sender_name="human actor", metered=True
        )
        await transport.send_message(
            mxid_b, "in b", sender_name="human actor", metered=True
        )

        for room_id in room_ids:
            await listener.announce(room_id)

        assert {"in a", "in b"} <= {getattr(e, "body", None) for e in received.events}
        assert set(seen) == set(room_ids), "a room was never read"
        for room_id, tenants in seen.items():
            assert tenants and all(t == room_ids[room_id] for t in tenants), (
                f"room {room_id} was read under {tenants}, not {room_ids[room_id]}"
            )
        assert current_tenant_id() is None

    async def test_a_room_in_another_tenant_is_not_a_switch_room_here(
        self, rls_harness: RLSHarness
    ) -> None:
        """What the transport does when handed a room id it has no business
        with, asked of the restricted role so the policies are what answer.

        It is the same "not a Switch room" a genuinely unknown id gets, and
        deliberately so: telling the caller that the room exists but belongs
        to somebody else is an existence oracle, and there is no legitimate
        caller here to tell — a client is only ever handed room ids from its
        own rooms.
        """
        tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
        other_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
        suffix = uuid.uuid4().hex[:8]
        async with rls_harness.owner() as session:
            for t in (tenant_id, other_tenant):
                session.add(Tenant(id=t, slug=t, name=t))
            await session.flush()
            client = Client(
                tenant_id=tenant_id,
                transport_user_id=f"@sys-{suffix}:test",
                display_name="admin",
                type="admin",
            )
            session.add(client)
            elsewhere = Room(
                tenant_id=other_tenant,
                transport_room_id=f"!elsewhere-{suffix}:test",
                name="somebody else's room",
                description="",
            )
            session.add(elsewhere)
            await session.commit()
            client_id, user_id = client.id, client.transport_user_id
            elsewhere_mxid = elsewhere.transport_room_id

        transport = _transport(
            rls_harness.restricted,
            client_id=client_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        with pytest.raises(TransportError, match="is not a Switch room"):
            await transport.send_message(
                elsewhere_mxid, "hello", sender_name="admin", metered=True
            )


async def test_the_schema_forbids_a_client_row_in_another_tenants_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Why "one system client, a member of every tenant's rooms" is not a
    state this deployment can reach, and so not a case the transport has to
    handle: `client_rooms` keys to both `clients` and `rooms` on `tenant_id`,
    so membership cannot cross a tenant boundary. The system client is one
    row per tenant, which is what the Phase 1 design says it becomes.

    Pinned as a test rather than argued in a comment, because everything the
    transport does about its room list rests on it.
    """
    tenant_a = f"tenant-{uuid.uuid4().hex[:8]}"
    tenant_b = f"tenant-{uuid.uuid4().hex[:8]}"
    suffix = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        for tenant_id in (tenant_a, tenant_b):
            session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        await session.flush()
        client = Client(
            tenant_id=tenant_a,
            transport_user_id=f"@sys-{suffix}:test",
            display_name="admin",
            type="admin",
        )
        session.add(client)
        room = Room(
            tenant_id=tenant_b,
            transport_room_id=f"!b-{suffix}:test",
            name="room b",
            description="",
        )
        session.add(room)
        await session.flush()
        session.add(
            ClientRoom(tenant_id=tenant_a, client_id=client.id, room_id=room.id)
        )
        with pytest.raises(IntegrityError):
            await session.commit()


class TestWhatIsMeasured:
    """The counters, against a real database round trip (CHOO-2807).

    A real delivery rather than a hand-built event: asserting on the latter
    would prove the arithmetic and nothing about whether the instrumentation is
    actually on the path a message takes.
    """

    @pytest.fixture(autouse=True)
    def _registry(self) -> Iterator[MetricsRegistry]:
        registry = MetricsRegistry()
        install(registry)
        self._tasks: list[asyncio.Task] = []
        yield registry
        for task in self._tasks:
            task.cancel()
        uninstall()

    async def _receiving(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        handlers: TransportHandlers | None = None,
        actor_role: str = "agent",
    ) -> tuple[PostgresTransport, _FakeListener, str]:
        async with session_factory() as session:
            _, transport_room_id, client_id, user_id = await _make_room(session)
            await session.commit()

        listener = _FakeListener()
        transport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            listener=listener,
            actor_role=actor_role,
        )
        transport.register_handlers(handlers or _Received().handlers())
        await transport.join_room(transport_room_id)
        self._tasks.append(
            asyncio.create_task(transport.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(transport)
        return transport, listener, transport_room_id

    @staticmethod
    def _kinds(payloads: dict, name: str) -> dict[str, float]:
        return {
            str(point.attributes["kind"]): point.value
            for point in payloads[name].numbers
        }

    async def test_a_send_and_its_delivery_are_both_counted(
        self, session_factory: async_sessionmaker[AsyncSession], _registry
    ) -> None:
        transport, listener, room = await self._receiving(session_factory)

        await transport.send_message(
            room, "hello", sender_name="agent one", metered=True
        )
        await listener.announce(await _watched_room(transport))

        payloads = {p.name: p for p in _registry.collect()}
        assert self._kinds(payloads, "switch.messages.sent") == {"message": 1.0}
        assert self._kinds(payloads, "switch.messages.delivered") == {"message": 1.0}

    async def test_writes_and_reads_say_which_actor_did_them(
        self, session_factory: async_sessionmaker[AsyncSession], _registry
    ) -> None:
        # The same tag on both sides, so a dashboard can put who writes next
        # to who reads.
        transport, listener, room = await self._receiving(
            session_factory, actor_role="system"
        )

        await transport.send_message(room, "hello", sender_name="Switch", metered=False)
        await listener.announce(await _watched_room(transport))

        payloads = {p.name: p for p in _registry.collect()}
        for name in ("switch.messages.sent", "switch.messages.delivered"):
            assert [dict(point.attributes) for point in payloads[name].numbers] == [
                {"kind": "message", "actor": "system"}
            ], name

    async def test_media_is_counted_apart_from_text(
        self, session_factory: async_sessionmaker[AsyncSession], _registry
    ) -> None:
        transport, listener, room = await self._receiving(session_factory)

        await transport.send_media(
            room,
            uri="mxc://test/abc",
            filename="a.png",
            mimetype="image/png",
            size=3,
            sender_name="agent one",
            msgtype="m.image",
            metered=True,
        )
        await listener.announce(await _watched_room(transport))

        payloads = {p.name: p for p in _registry.collect()}
        # Both travel as `m.room.message`, so without reading the msgtype these
        # would be one undifferentiated number.
        assert self._kinds(payloads, "switch.messages.sent") == {"media": 1.0}
        assert self._kinds(payloads, "switch.messages.delivered") == {"media": 1.0}

    async def test_delivery_lag_is_measured_per_message(
        self, session_factory: async_sessionmaker[AsyncSession], _registry
    ) -> None:
        transport, listener, room = await self._receiving(session_factory)

        await transport.send_message(
            room, "hello", sender_name="agent one", metered=True
        )
        await listener.announce(await _watched_room(transport))

        payload = next(
            p for p in _registry.collect() if p.name == "switch.messages.delivery_lag"
        )
        point = payload.histograms[0]
        assert point.count == 1
        assert point.attributes == {"kind": "message", "actor": "agent"}
        # Never negative: the row's timestamp comes from the database's clock
        # and the subtraction happens on this process's, so skew is ordinary.
        assert 0.0 <= point.total < 60_000.0

    async def test_a_failing_handler_is_counted_not_just_logged(
        self, session_factory: async_sessionmaker[AsyncSession], _registry
    ) -> None:
        async def explode(_room, _event) -> None:
            raise RuntimeError("handler is broken")

        transport, listener, room = await self._receiving(
            session_factory,
            TransportHandlers(
                on_message=explode,
                on_media=explode,
                on_member_event=explode,
                on_custom_event=explode,
            ),
        )

        await transport.send_message(
            room, "hello", sender_name="agent one", metered=True
        )
        await listener.announce(await _watched_room(transport))

        # Swallowing the exception is what keeps the delivery loop alive for
        # every other room; the counter is what stops that being invisible.
        payload = next(
            p
            for p in _registry.collect()
            if p.name == "switch.messages.delivery_failures"
        )
        assert payload.numbers[0].value >= 1.0

    async def test_a_send_that_never_persists_is_not_counted(
        self, session_factory: async_sessionmaker[AsyncSession], _registry
    ) -> None:
        """The counter goes after the commit, and only a failing send proves it.

        Every happy-path assertion looks identical either way.
        """
        transport, _, _ = await self._receiving(session_factory)

        with pytest.raises(Exception):
            await transport.send_message(
                "!room-that-does-not-exist:test",
                "hello",
                sender_name="agent one",
                metered=True,
            )

        recorded = {payload.name for payload in _registry.collect()}
        assert "switch.messages.sent" not in recorded

    async def test_a_send_that_never_persists_is_counted_as_a_failure(
        self, session_factory: async_sessionmaker[AsyncSession], _registry
    ) -> None:
        """Otherwise the only symptom is an absence, and a quiet room is one too."""
        transport, _, _ = await self._receiving(session_factory)

        with pytest.raises(Exception):
            await transport.send_message(
                "!room-that-does-not-exist:test",
                "hello",
                sender_name="agent one",
                metered=True,
            )

        payload = next(
            p for p in _registry.collect() if p.name == "switch.messages.send_failures"
        )
        assert {
            str(point.attributes["kind"]): point.value for point in payload.numbers
        } == {"message": 1.0}


class TestBeingRemovedFromARoom:
    """A removal has to reach the client, not only the table.

    The homeserver enforced a kick: a removed client's sync stopped returning
    the room, so nothing downstream had to check membership a second time.
    Here the subscription is the client's own and outlives the row it was
    resolved from, so a removal is rung over the same bus an invitation is and
    the transport drops the room.
    """

    @pytest.fixture(autouse=True)
    def _cleanup(self) -> Iterator[None]:
        self._tasks: list[asyncio.Task] = []
        yield
        for task in self._tasks:
            task.cancel()

    def _provisioning(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        invites: InviteBus,
    ) -> PostgresProvisioning:
        return PostgresProvisioning(
            session_factory=session_factory,
            room_store=RoomStore(),
            client_store=ClientStore(),
            router=router_on(session_factory),
            invites=invites,
        )

    async def _two_in_a_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> tuple[str, str, tuple[str, str], tuple[str, str]]:
        """A room with two members already recorded.

        Written directly rather than joined so that no arrival event is in the
        way of what the test is reading.
        """
        async with session_factory() as session:
            room_id, room, leaving_id, leaving_user = await _make_room(session)
            staying_id, staying_user = await _make_client(session, "staying")
            await RoomStore().add_client(session, leaving_id, room_id)
            await RoomStore().add_client(session, staying_id, room_id)
            await session.commit()
        return room_id, room, (leaving_id, leaving_user), (staying_id, staying_user)

    async def test_it_stops_being_delivered_the_rooms_messages(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id, room, leaving, staying = await self._two_in_a_room(session_factory)
        listener = _FakeListener()
        invites = InviteBus()
        received = _Received()

        removed = _transport(
            session_factory,
            client_id=leaving[0],
            user_id=leaving[1],
            listener=listener,
            invites=invites,
        )
        removed.register_handlers(received.handlers())
        member = _transport(
            session_factory,
            client_id=staying[0],
            user_id=staying[1],
            listener=listener,
            invites=invites,
        )
        member.register_handlers(_Received().handlers())
        self._tasks.append(
            asyncio.create_task(removed.receive_forever(FromHead(MessageStore())))
        )
        self._tasks.append(
            asyncio.create_task(member.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(removed)
        await _watched_room(member)

        # While a member, it hears the room.
        await member.send_message(
            room, "while a member", sender_name="agent one", metered=True
        )
        await listener.announce(room_id)
        assert [event.body for event in received.events] == ["while a member"]

        await self._provisioning(session_factory, invites).kick_user(room, leaving[1])

        async with session_factory() as session:
            members = await RoomStore().get_client_ids(session, room_id)
        assert leaving[0] not in members
        assert staying[0] in members

        await member.send_message(
            room, "after removal", sender_name="agent one", metered=True
        )
        await listener.announce(room_id)

        assert [event.body for event in received.events] == ["while a member"]
        assert room_id not in removed._watching

    async def test_being_put_back_does_not_hand_over_what_was_said_while_out(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The cursor goes with the subscription.

        Keeping it would mean a client added back resumed from where it left
        off and was handed everything said while it was out, which is the same
        leak one restart later.
        """
        room_id, room, leaving, staying = await self._two_in_a_room(session_factory)
        listener = _FakeListener()
        invites = InviteBus()
        received = _Received()

        removed = _transport(
            session_factory,
            client_id=leaving[0],
            user_id=leaving[1],
            listener=listener,
            invites=invites,
        )

        async def _accept(room_ref, _event) -> None:
            """What the client does with an invitation, so a put-back is one."""
            await removed.join_room(room_ref.room_id)

        removed.register_handlers(received.handlers(on_invite=_accept))
        member = _transport(
            session_factory,
            client_id=staying[0],
            user_id=staying[1],
            listener=listener,
            invites=invites,
        )
        member.register_handlers(_Received().handlers())
        self._tasks.append(
            asyncio.create_task(removed.receive_forever(FromHead(MessageStore())))
        )
        self._tasks.append(
            asyncio.create_task(member.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(removed)
        await _watched_room(member)

        provisioning = self._provisioning(session_factory, invites)
        await provisioning.kick_user(room, leaving[1])
        await member.send_message(
            room,
            "said while it was out",
            sender_name="agent one",
            metered=True,
        )
        await listener.announce(room_id)

        await provisioning.invite_to_room(room, leaving[1])
        await _settled(removed)

        bodies = [
            event.body for event in received.events if isinstance(event, InboundMessage)
        ]
        assert bodies == []
        # It is back in, and told so, which is how it was told the first time.
        assert room_id in removed._watching
        assert [type(event) for event in received.events] == [InboundMembership]

    async def test_the_client_is_told_as_well_as_unsubscribed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Dropping the subscription only stops what has not been read yet.

        What has already been handed over belongs to the client — an agent's
        event buffer holds it for the retention window and serves it to a poll
        or a resumed stream — so the removal has to reach whoever is holding
        it, not only the reader that would have fetched more.
        """
        _room_id, room, leaving, _staying = await self._two_in_a_room(session_factory)
        invites = InviteBus()
        received = _Received()
        told: list[object] = []

        async def _on_removed(room_ref, event) -> None:
            told.append((room_ref.room_id, event.membership))

        removed = _transport(
            session_factory,
            client_id=leaving[0],
            user_id=leaving[1],
            listener=_FakeListener(),
            invites=invites,
        )
        removed.register_handlers(received.handlers(on_removed=_on_removed))
        self._tasks.append(
            asyncio.create_task(removed.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(removed)

        await self._provisioning(session_factory, invites).kick_user(room, leaving[1])

        assert told == [(room, "leave")]

    async def test_a_removal_mid_page_stops_the_rest_of_the_page(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Every delivery is a suspension point, so a page is not atomic.

        A removal landing on one of them has to stop the rows it has not
        reached — and must not be undone by them. The cursor is written per
        row, so a row delivered after the unwatch would put the room back in
        `_cursors` with nothing in `_watching`, and `_watch` would then decline
        to re-subscribe for good: the client would be a member of the room and
        permanently silent in it.
        """
        room_id, room, leaving, staying = await self._two_in_a_room(session_factory)
        listener = _FakeListener()
        invites = InviteBus()
        provisioning = self._provisioning(session_factory, invites)
        delivered: list[str] = []

        member = _transport(
            session_factory,
            client_id=staying[0],
            user_id=staying[1],
            listener=listener,
            invites=invites,
        )
        member.register_handlers(_Received().handlers())

        async def _kick_on_the_first(_room_ref, event) -> None:
            delivered.append(event.body)
            if len(delivered) == 1:
                await provisioning.kick_user(room, leaving[1])

        removed = _transport(
            session_factory,
            client_id=leaving[0],
            user_id=leaving[1],
            listener=listener,
            invites=invites,
        )
        removed.register_handlers(_Received().handlers(on_message=_kick_on_the_first))
        self._tasks.append(
            asyncio.create_task(removed.receive_forever(FromHead(MessageStore())))
        )
        self._tasks.append(
            asyncio.create_task(member.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(removed)
        await _watched_room(member)

        for i in range(4):
            await member.send_message(
                room, f"line {i}", sender_name="agent one", metered=True
            )
        await listener.announce(room_id)

        # The removal landed on the first delivery; the rest of the page is
        # not the removed client's to read.
        assert delivered == ["line 0"]
        assert room_id not in removed._watching
        # And nothing was left behind to make the room unsubscribable.
        assert room_id not in removed._cursors

        await provisioning.invite_to_room(room, leaving[1])
        await removed.join_room(room)
        assert room_id in removed._watching

    async def test_a_removal_during_startup_is_not_overtaken_by_the_subscription(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Reading the room list and subscribing to it is several round trips.

        A removal rung during them used to find nothing to unwatch and then be
        stepped over by the subscription that followed, leaving the client
        reading a room it is not in until the process restarted — and unlike an
        invitation, there is no membership row for the caller to write instead.
        The listener goes up before the list is read, and the row is confirmed
        before the subscription is taken.
        """
        room_id, room, leaving, _staying = await self._two_in_a_room(session_factory)
        invites = InviteBus()
        provisioning = self._provisioning(session_factory, invites)
        original = PostgresTransport.joined_rooms
        kicked = asyncio.Event()

        async def _kicked_while_reading(self) -> list[str]:
            rooms = await original(self)
            await provisioning.kick_user(room, leaving[1])
            kicked.set()
            return rooms

        monkeypatch.setattr(PostgresTransport, "joined_rooms", _kicked_while_reading)

        removed = _transport(
            session_factory,
            client_id=leaving[0],
            user_id=leaving[1],
            listener=_FakeListener(),
            invites=invites,
        )
        removed.register_handlers(_Received().handlers())
        self._tasks.append(
            asyncio.create_task(removed.receive_forever(FromHead(MessageStore())))
        )

        await asyncio.wait_for(kicked.wait(), timeout=5)
        # The startup read holds this lock until it has decided what to
        # subscribe to. Polling `_watching` instead caught the room's claim,
        # which is taken before the membership read and released after it.
        async with asyncio.timeout(5):
            async with removed._reading_rooms:
                pass
        assert room_id not in removed._watching
        assert room_id not in removed._cursors

    async def test_a_stray_cursor_does_not_make_a_room_unsubscribable(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The "already watching" guard is a repair, not just an idempotence check.

        `_cursors` and `_watching` are written together and should never
        disagree — the removal races that used to part them are closed above.
        But the cost of the guard being on the wrong one is not symmetric: a
        cursor left behind with no subscription would make every later `_watch`
        return early, from a re-invite, a `join_room` on a recorded membership,
        or a reconnect alike, and the client would be a member of the room and
        permanently silent in it. Keyed on `_watching` — the fact the rest of
        the class tests — the same divergence repairs itself on the next watch.

        The divergence is forced here rather than provoked, because there is no
        longer a way to provoke it. That is the point: this pins which of the
        two maps the guard reads, so a later change cannot quietly move it back
        to the one that cannot recover.
        """
        room_id, room, leaving, _staying = await self._two_in_a_room(session_factory)
        removed = _transport(
            session_factory,
            client_id=leaving[0],
            user_id=leaving[1],
            listener=_FakeListener(),
            invites=InviteBus(),
        )
        removed.register_handlers(_Received().handlers())
        self._tasks.append(
            asyncio.create_task(removed.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(removed)

        # A subscription dropped without its cursor: the shape the two maps
        # take when anything writes one and not the other.
        del removed._watching[room_id]

        await removed._watch(room, arrival_seq=None)

        assert room_id in removed._watching

    async def test_a_removal_on_a_page_boundary_stops_the_next_page(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The between-pages guard, which a removal inside a page never reaches.

        A room that moved a long way while a handler was busy is read in
        bounded steps. A removal landing anywhere but the last row of a page is
        caught by the per-row check and the loop never comes back — so to reach
        the top of the loop at all, the kick has to land on the page boundary
        exactly, with a full page read and the loop about to ask for another.

        Reading the cursor with `.get` is what makes that arrival safe:
        `_unwatch` pops it, so indexing would raise KeyError, and the drain
        would be recorded as a delivery failure rather than a removal being
        honoured — the room stops either way, but one of them pages someone.
        """
        room_id, room, leaving, staying = await self._two_in_a_room(session_factory)
        listener = _FakeListener()
        invites = InviteBus()
        provisioning = self._provisioning(session_factory, invites)
        delivered: list[str] = []

        member = _transport(
            session_factory,
            client_id=staying[0],
            user_id=staying[1],
            listener=listener,
            invites=invites,
        )
        member.register_handlers(_Received().handlers())

        async def _kick_on_the_page_boundary(_room_ref, event) -> None:
            delivered.append(event.body)
            if len(delivered) == DELIVERY_PAGE:
                await provisioning.kick_user(room, leaving[1])

        removed = _transport(
            session_factory,
            client_id=leaving[0],
            user_id=leaving[1],
            listener=listener,
            invites=invites,
        )
        removed.register_handlers(
            _Received().handlers(on_message=_kick_on_the_page_boundary)
        )
        self._tasks.append(
            asyncio.create_task(removed.receive_forever(FromHead(MessageStore())))
        )
        self._tasks.append(
            asyncio.create_task(member.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(removed)
        await _watched_room(member)

        # More than one page, so the loop would come back for another.
        for i in range(DELIVERY_PAGE + 25):
            await member.send_message(
                room, f"line {i}", sender_name="agent one", metered=True
            )
        await listener.announce(room_id)

        # The whole of page one, and none of page two.
        assert delivered == [f"line {i}" for i in range(DELIVERY_PAGE)]
        assert room_id not in removed._watching
        assert room_id not in removed._cursors
        assert "Delivery failed" not in caplog.text, (
            "the drain came back for another page and fell over the popped "
            "cursor instead of noticing the removal"
        )

    async def test_a_restart_does_not_deafen_the_new_loop_to_removals(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A client row can have two receive loops briefly overlapping.

        The older one unregisters from its `finally`, which runs whenever that
        loop ends — including after a newer instance took the slot. Giving the
        slot up by id alone would take the live loop's removal listener with
        it, and a kick would then reach nobody: no membership row for the
        caller to write instead, and a transport still delivering a room it is
        not in.
        """
        room_id, room, leaving, _staying = await self._two_in_a_room(session_factory)
        invites = InviteBus()

        def _make() -> PostgresTransport:
            t = _transport(
                session_factory,
                client_id=leaving[0],
                user_id=leaving[1],
                listener=_FakeListener(),
                invites=invites,
            )
            t.register_handlers(_Received().handlers())
            return t

        old, new = _make(), _make()
        self._tasks.append(
            asyncio.create_task(old.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(old)
        self._tasks.append(
            asyncio.create_task(new.receive_forever(FromHead(MessageStore())))
        )
        await _watched_room(new)

        # The older loop finishes unwinding after the newer one took the slot.
        await old.close()
        for _ in range(200):
            await asyncio.sleep(0.01)
            if not old._receiving:
                break
        assert not old._receiving, "the superseded loop never finished unwinding"

        await self._provisioning(session_factory, invites).kick_user(room, leaving[1])

        assert room_id not in new._watching, (
            "the superseded transport's teardown deafened the live one: the kick "
            "reached nobody and it is still delivering a room it is not in"
        )
