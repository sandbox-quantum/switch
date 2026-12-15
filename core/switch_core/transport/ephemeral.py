"""How presence reaches the clients watching a room.

Some events are announced and never stored: runtime state today, typing if it
ever returns. Their next value replaces them, so a row in `messages` would put
something in the room's ordering that no reader is ever shown, and a delivery
cursor would faithfully replay a status that stopped being true minutes ago.
The message log is deliberately not their home.

But a Postgres transport delivers by reading rows, so dropping the write also
dropped the delivery: runtime state was captured in `agent_runtime_states` and
reached nobody, which is why an agent going busy stopped showing up on a
bridged channel.

This is the delivery, without the storage: a local fan-out to the transports
watching that room, plus — when attached to a `SignalBus` — cross-replica
fan-out over Postgres `LISTEN/NOTIFY` (`EPHEMERAL_SIGNAL_KIND`) so presence
announcements cross replica boundaries (including mixed Python + Rust replicas)
without writing to `messages`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from switch_core.transport.types import InboundCustomEvent

if TYPE_CHECKING:
    from switch_core.signals import SignalBus

logger = logging.getLogger(__name__)

EphemeralHandler = Callable[[InboundCustomEvent], Awaitable[None]]

EPHEMERAL_SIGNAL_KIND = "ephemeral.event"


class EphemeralBus:
    """Routes an unstored room event to whoever is watching that room,
    both locally and (when attached to a `SignalBus`) across replicas."""

    def __init__(self, *, signal_bus: SignalBus | None = None) -> None:
        self._handlers: dict[str, set[EphemeralHandler]] = {}
        self._signal_bus = signal_bus
        self._tasks: set[asyncio.Task[None]] = set()
        if signal_bus is not None:
            signal_bus.handle(EPHEMERAL_SIGNAL_KIND, self._on_signal)

    def subscribe(self, transport_room_id: str, handler: EphemeralHandler) -> None:
        self._handlers.setdefault(transport_room_id, set()).add(handler)

    def unsubscribe(self, transport_room_id: str, handler: EphemeralHandler) -> None:
        self._handlers.get(transport_room_id, set()).discard(handler)

    async def _deliver_local(
        self, transport_room_id: str, event: InboundCustomEvent
    ) -> None:
        for handler in list(self._handlers.get(transport_room_id, ())):
            try:
                await handler(event)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error(
                    "A watcher failed handling %s in room %s",
                    event.event_type,
                    transport_room_id,
                    exc_info=True,
                )

    def _on_signal(self, payload: dict[str, Any]) -> None:
        room_id = payload.get("room_id")
        if not isinstance(room_id, str) or not self._handlers.get(room_id):
            return
        event = InboundCustomEvent(
            room_id=room_id,
            event_id=str(payload.get("event_id", "")),
            sender=str(payload.get("sender", "")),
            event_type=str(payload.get("event_type", "")),
            content=payload.get("content")
            if isinstance(payload.get("content"), dict)
            else {},
            timestamp=int(payload.get("timestamp", 0)),
        )
        task = asyncio.create_task(
            self._deliver_local(room_id, event),
            name=f"ephemeral-signal-{room_id}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def publish(self, transport_room_id: str, event: InboundCustomEvent) -> None:
        """Hand the event to every local watcher and, when a `SignalBus` is
        attached, broadcast it over Postgres `NOTIFY` to peer replicas.

        A handler that raises is logged rather than propagated: this is
        presence, and failing the send of a status update because one listener
        mishandled it would turn a cosmetic problem into a real one.
        """
        await self._deliver_local(transport_room_id, event)
        if self._signal_bus is not None:
            try:
                self._signal_bus.publish(
                    EPHEMERAL_SIGNAL_KIND,
                    room_id=transport_room_id,
                    event_id=event.event_id,
                    sender=event.sender,
                    event_type=event.event_type,
                    content=event.content,
                    timestamp=event.timestamp,
                )
            except ValueError:
                logger.warning(
                    "Skipping cross-replica broadcast of oversized %s event in room %s",
                    event.event_type,
                    transport_room_id,
                )
