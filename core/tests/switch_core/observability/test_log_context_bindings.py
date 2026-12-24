"""The context fields are actually bound, not merely bindable.

Asserting a field *can* be bound proves it exists and nothing about whether
anything sets it, and a log field nobody binds is worse than no field: a column
of nulls that reads as "this never has a room" rather than "nobody wrote one".
So each test here drives a real code path and asserts the value reaches a
`LogRecord` — the filter is on the handler, so a bound value lands on every
record underneath it, including records from libraries.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from switch_core.bridges.agent.protocol.agent_connections import (
    HEARTBEAT_LAPSED,
    PROTOCOL_VERSION,
    AgentConnectionRegistry,
    ClientDeclaration,
)
from switch_core.bridges.agent.protocol.positions import OWN_EVENTS
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.slack.adapter import SlackAdapter
from switch_core.logging_context import LogContextFilter, current_log_context
from switch_core.tenant_context import no_tenant
from switch_core.transport import InboundMessage as TransportMessage
from switch_core.transport import RoomRef
from switch_core.transport.postgres import ExtraRooms, PostgresTransport


class _Capture(logging.Handler):
    """Records with the context filter applied, as the real handler has it."""

    def __init__(self) -> None:
        super().__init__()
        self.addFilter(LogContextFilter(default_tenant_id="default"))
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def fields(self, name: str) -> list[Any]:
        return [getattr(record, name, None) for record in self.records]


@pytest.fixture
def captured():
    handler = _Capture()
    root = logging.getLogger()
    root.addHandler(handler)
    previous = root.level
    root.setLevel(logging.DEBUG)
    yield handler
    root.removeHandler(handler)
    root.setLevel(previous)


class TestTheDeliveryLoopBindsItsRoom:
    """The loop drains each room in a task of its own, and its failure path
    names the room in the message. Everything *underneath* the drain — the
    handlers, the stores, whatever they log — had no room on it at all, which
    is most of what a stalled room produces."""

    async def test_a_failing_drain_carries_the_room(self, captured: _Capture) -> None:
        transport = object.__new__(PostgresTransport)
        transport.user_id = "@someone:test"  # type: ignore[attr-defined]
        transport._actor_role = "agent"  # type: ignore[attr-defined]
        transport._wake = asyncio.Event()  # type: ignore[attr-defined]
        transport._pending = {"room-7": None}  # type: ignore[attr-defined]
        transport._draining = set()  # type: ignore[attr-defined]
        transport._rooms_at_once = 1  # type: ignore[attr-defined]
        transport._extra_rooms = ExtraRooms(0)  # type: ignore[attr-defined]
        transport._holding_extra = set()  # type: ignore[attr-defined]
        transport._stopping = False  # type: ignore[attr-defined]

        async def _boom(room_id: str) -> None:
            logging.getLogger("switch_core.test").info("inside the drain")
            raise RuntimeError("delivery blew up")

        transport._drain_room = _boom  # type: ignore[attr-defined]
        transport._wake.set()

        loop = asyncio.create_task(transport._deliver_forever_unbound())
        await asyncio.sleep(0.05)
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop

        # Both the line the drain itself logged and the loop's own error line.
        assert "room-7" in captured.fields("room_id")
        assert captured.fields("room_id").count("room-7") >= 2

    async def test_the_binding_does_not_outlive_the_loop(
        self, captured: _Capture
    ) -> None:
        """A `ContextVar` set and never reset would leak one room's id onto
        every later line in the same task."""
        transport = object.__new__(PostgresTransport)
        transport.user_id = "@someone:test"  # type: ignore[attr-defined]
        transport._actor_role = "agent"  # type: ignore[attr-defined]
        transport._wake = asyncio.Event()  # type: ignore[attr-defined]
        transport._pending = {"room-7": None}  # type: ignore[attr-defined]
        transport._draining = set()  # type: ignore[attr-defined]
        transport._rooms_at_once = 1  # type: ignore[attr-defined]
        transport._extra_rooms = ExtraRooms(0)  # type: ignore[attr-defined]
        transport._holding_extra = set()  # type: ignore[attr-defined]
        transport._stopping = False  # type: ignore[attr-defined]

        async def _ok(room_id: str) -> None:
            return None

        transport._drain_room = _ok  # type: ignore[attr-defined]
        transport._wake.set()

        loop = asyncio.create_task(transport._deliver_forever_unbound())
        await asyncio.sleep(0.05)
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop

        assert current_log_context().room_id is None


class TestTheProtocolBindsItsAgent:
    """A close is swept by the registry's own bookkeeping rather than called
    by an agent, so there is no request context to inherit — and it is exactly
    the line somebody goes looking for when one agent will not stay connected.

    The buffer's overflow warning used to be tested here too. The db-buffer has
    no per-agent cap, so that warning is gone; what replaced it, retention, is
    a per-tenant sweep that counts what it deletes rather than logging it per
    agent (see test_agent_protocol_metrics)."""

    def test_a_closing_connection_carries_the_agent(self, captured: _Capture) -> None:
        registry = AgentConnectionRegistry()
        registry.open(
            agent_id="agent-42",
            connection_id="c1",
            scope="single",  # type: ignore[arg-type]
            delivery_filter="all",  # type: ignore[arg-type]
            spawn_capable=False,
            position={OWN_EVENTS: 0},
            declaration=ClientDeclaration(speaks=PROTOCOL_VERSION),
            expected_generation=None,
        )

        registry.close("c1", HEARTBEAT_LAPSED)

        closed = [r for r in captured.records if "[CONN] closed" in r.getMessage()]
        assert closed, "the registry did not report the close at all"
        assert all(getattr(r, "agent_id", None) == "agent-42" for r in closed)


class TestTheBridgeInboundPathBindsItsRoom:
    """`_traced` already resolves the channel's room to find the tenant, so the
    id is in hand — it just was not a field. An inbound platform event fans out
    across room lookup, identity provisioning and the transport, and none of
    those lines could be attributed to a room."""

    async def test_an_inbound_event_carries_the_room_it_is_for(
        self, captured: _Capture
    ) -> None:
        bridge = _collaboration_core("slack", channel_to_room={"C1": ["room-5"]})

        async def handler(event) -> None:
            logging.getLogger("switch_core.test").info("handling the event")

        await bridge._traced("message", handler)(_InboundEvent("C1"))

        handled = [
            r for r in captured.records if "handling the event" in r.getMessage()
        ]
        assert handled, "the handler never ran"
        assert all(getattr(r, "room_id", None) == "room-5" for r in handled)

    async def test_a_channel_with_no_room_yet_binds_nothing(
        self, captured: _Capture
    ) -> None:
        """Auto-room-creation, still ahead of the handler. There is no room to
        name, and inventing one would be worse than the absence — `None` is the
        honest reading."""
        bridge = _collaboration_core("slack", channel_to_room={})

        async def handler(event) -> None:
            logging.getLogger("switch_core.test").info("handling the event")

        await bridge._traced("message", handler)(_InboundEvent("C-unknown"))

        handled = [
            r for r in captured.records if "handling the event" in r.getMessage()
        ]
        assert handled
        assert all(getattr(r, "room_id", None) is None for r in handled)

    async def test_an_inbound_event_names_its_bridge_and_channel(
        self, captured: _Capture
    ) -> None:
        bridge = _collaboration_core("slack", channel_to_room={"C1": ["room-5"]})

        async def handler(event) -> None:
            logging.getLogger("switch_core.test").info("handling the event")

        with no_tenant():
            await bridge._traced("message", handler)(_InboundEvent("C1"))

        [handled] = _logged(captured, "handling the event")
        assert _bridge_fields(handled) == {
            "tenant_id": "tenant-1",
            "bridge": "collaboration",
            "platform": "slack",
            "bridge_id": "bridge-1",
            "bridge_name": "Test workspace",
            "channel_id": "C1",
            "room_id": "room-5",
        }


class TestTheBridgeOutboundPathNamesItsChannel:
    """A relay out runs under the transport's delivery loop, which knows the
    room but not which bridge, workspace or channel the platform call is for."""

    async def test_a_relay_out_names_its_bridge_channel_room_and_tenant(
        self, captured: _Capture
    ) -> None:
        bridge = _collaboration_core("slack", channel_to_room={"C1": ["room-5"]})
        bridge._adapter = SlackAdapter.__new__(SlackAdapter)  # type: ignore[attr-defined]
        bridge._workspace_consumer_transport_user_id = "@bridge:test"  # type: ignore[attr-defined]

        async def _not_human(sender: str) -> bool:
            return False

        async def _channel(room_id: str) -> str:
            return "C1"

        async def _relay(channel_id: str, event: object) -> None:
            logging.getLogger("switch_core.test").error("the platform refused it")

        bridge._is_human_sender = _not_human  # type: ignore[method-assign]
        bridge._channel_for_room = _channel  # type: ignore[method-assign]
        bridge._relay_outbound_message = _relay  # type: ignore[method-assign]

        with no_tenant():
            await bridge.handle_outbound_message(
                RoomRef("!room:test"),
                TransportMessage(
                    room_id="!room:test",
                    event_id="$1",
                    sender="@agent:test",
                    timestamp=0,
                    content={},
                    body="hi",
                ),
            )

        [refused] = _logged(captured, "the platform refused it")
        assert _bridge_fields(refused) == {
            "tenant_id": "tenant-1",
            "bridge": "collaboration",
            "platform": "slack",
            "bridge_id": "bridge-1",
            "bridge_name": "Test workspace",
            "channel_id": "C1",
            "room_id": "room-5",
        }


class TestTheBridgeBackgroundReadsNameTheirChannel:
    """Member listings and read-backs run in the bridge's own tasks, with no
    request or inbound event around them, so their adapter lines named nothing
    but the deployment's placeholder tenant."""

    async def test_a_member_listing_names_its_channel_room_and_tenant(
        self, captured: _Capture
    ) -> None:
        bridge = _collaboration_core("slack", channel_to_room={"C1": ["room-5"]})
        bridge._member_sync_pending = {"C1": None}  # type: ignore[attr-defined]
        bridge._member_sync_everything = False  # type: ignore[attr-defined]
        bridge._member_sync_running = True  # type: ignore[attr-defined]

        async def _sync(channel_id: str) -> None:
            logging.getLogger("switch_core.test").warning("could not list members")
            raise RuntimeError("the listing failed")

        bridge.sync_channel_members = _sync  # type: ignore[method-assign]

        await bridge._run_member_sync()

        listed = _logged(captured, "could not list members")
        failed = _logged(captured, "Could not line up")
        assert listed and failed
        for record in listed + failed:
            assert _bridge_fields(record) == {
                "tenant_id": "tenant-1",
                "bridge": "collaboration",
                "platform": "slack",
                "bridge_id": "bridge-1",
                "bridge_name": "Test workspace",
                "channel_id": "C1",
                "room_id": "room-5",
            }

    async def test_a_read_back_names_its_bridge_and_tenant(
        self, captured: _Capture
    ) -> None:
        bridge = _collaboration_core("slack", channel_to_room={"C1": ["room-5"]})

        class _Adapter:
            sends_missed_events_again = True

            def listening(self) -> bool:
                return True

            async def read_back(self, since: object, channel_ids: object) -> int:
                logging.getLogger("switch_core.test").warning("could not read C1")
                return 0

        bridge._adapter = _Adapter()  # type: ignore[attr-defined]

        with no_tenant():
            await bridge._read_back_now(datetime.now(UTC))

        [unread] = _logged(captured, "could not read C1")
        assert _bridge_fields(unread) == {
            "tenant_id": "tenant-1",
            "bridge": "collaboration",
            "platform": "slack",
            "bridge_id": "bridge-1",
            "bridge_name": "Test workspace",
            "channel_id": None,
            "room_id": None,
        }


def _logged(captured: _Capture, text: str) -> list[logging.LogRecord]:
    return [r for r in captured.records if text in r.getMessage()]


def _bridge_fields(record: logging.LogRecord) -> dict[str, Any]:
    names = (
        "tenant_id",
        "bridge",
        "platform",
        "bridge_id",
        "bridge_name",
        "channel_id",
        "room_id",
    )
    return {name: getattr(record, name, None) for name in names}


class _InboundEvent:
    def __init__(self, channel_id: str) -> None:
        self.channel_id = channel_id


def _collaboration_core(bridge_type: str, *, channel_to_room: dict[str, list[str]]):
    """A `CollaborationCore` with only what `_traced` reads.

    Through `__new__` for the reason the outbound one is: the real constructor
    wants an adapter and six stores, none of which this path touches.
    """
    core = object.__new__(CollaborationCore)
    core._bridge_type = bridge_type  # type: ignore[attr-defined]
    core._bridge_id = "bridge-1"  # type: ignore[attr-defined]
    core._bridge_display_name = "Test workspace"  # type: ignore[attr-defined]
    core._bridge_tenant_id = "tenant-1"  # type: ignore[attr-defined]
    core._channel_to_room = channel_to_room  # type: ignore[attr-defined]

    async def _room_tenant(room_id: str) -> str:
        return "tenant-1"

    core._room_tenant = _room_tenant  # type: ignore[attr-defined]
    return core
