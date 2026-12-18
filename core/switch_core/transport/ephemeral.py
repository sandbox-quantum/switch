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
watching that room, plus cross-replica fan-out over Postgres `LISTEN/NOTIFY`
(`SignalBus`, kind `ephemeral.event`) so presence announcements cross replica
boundaries without writing to `messages`. Remote signals for each room are
drained sequentially through a per-room queue so updates (e.g. `busy` then
`idle`) are never applied out of order.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from switch_core.transport.types import InboundCustomEvent

logger = logging.getLogger(__name__)

EphemeralHandler = Callable[[InboundCustomEvent], Awaitable[None]]

EPHEMERAL_SIGNAL_KIND = "ephemeral.event"


class EphemeralSignalPort(Protocol):
    """Minimal subset of `SignalBus` used by `EphemeralBus`."""

    def handle(self, kind: str, handler: Callable[[dict[str, Any]], None]) -> None: ...

    def publish(self, kind: str, **fields: Any) -> None: ...


class LocalSignalBus:
    """In-process no-op `EphemeralSignalPort` for single-process tests."""

    def handle(self, kind: str, handler: Callable[[dict[str, Any]], None]) -> None:
        return None

    def publish(self, kind: str, **fields: Any) -> None:
        return None


class EphemeralBus:
    """Routes an unstored room event to whoever is watching that room,
    both locally and across replicas via `signal_bus`."""

    def __init__(self, signal_bus: EphemeralSignalPort) -> None:
        self._handlers: dict[str, set[EphemeralHandler]] = {}
        self._signal_bus = signal_bus
        self._room_queues: dict[str, asyncio.Queue[InboundCustomEvent]] = {}
        self._room_workers: dict[str, asyncio.Task[None]] = {}
        signal_bus.handle(EPHEMERAL_SIGNAL_KIND, self._on_signal)

    @classmethod
    def local_only(cls) -> EphemeralBus:
        """Single-process bus for tests that do not run a `SignalBus`."""
        return cls(LocalSignalBus())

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

    async def _drain_room(self, room_id: str) -> None:
        queue = self._room_queues[room_id]
        try:
            while not queue.empty():
                event = queue.get_nowait()
                await self._deliver_local(room_id, event)
        finally:
            if queue.empty():
                self._room_queues.pop(room_id, None)
                self._room_workers.pop(room_id, None)
            else:
                self._room_workers[room_id] = asyncio.create_task(
                    self._drain_room(room_id),
                    name=f"ephemeral-signal-{room_id}",
                )

    def _on_signal(self, payload: dict[str, Any]) -> None:
        room_id = payload.get("room_id")
        if not isinstance(room_id, str) or not self._handlers.get(room_id):
            return
        raw_content = payload.get("content")
        content: dict[str, object] = (
            raw_content if isinstance(raw_content, dict) else {}
        )
        event = InboundCustomEvent(
            room_id=room_id,
            event_id=str(payload.get("event_id", "")),
            sender=str(payload.get("sender", "")),
            event_type=str(payload.get("event_type", "")),
            content=content,
            timestamp=int(payload.get("timestamp", 0)),
        )
        queue = self._room_queues.setdefault(room_id, asyncio.Queue())
        queue.put_nowait(event)
        worker = self._room_workers.get(room_id)
        if worker is None or worker.done():
            self._room_workers[room_id] = asyncio.create_task(
                self._drain_room(room_id),
                name=f"ephemeral-signal-{room_id}",
            )

    async def publish(self, transport_room_id: str, event: InboundCustomEvent) -> None:
        """Hand the event to every local watcher and broadcast it over Postgres
        `NOTIFY` to peer replicas via `signal_bus`.

        A handler that raises is logged rather than propagated: this is
        presence, and failing the send of a status update because one listener
        mishandled it would turn a cosmetic problem into a real one.
        """
        await self._deliver_local(transport_room_id, event)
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
