from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from switch_core.bridges.collaboration.adapter import PlatformThrottled
from switch_core.clients.actor import Actor, ClientConfig
from switch_core.clients.consumer import Consumer
from switch_core.events import CommandEvent
from switch_core.logging_context import log_context
from switch_core.transport import (
    DeliveryDeferred,
    InboundMedia,
    InboundMessage,
    RoomRef,
)

if TYPE_CHECKING:
    from switch_core.bridges.collaboration.collaboration_core import CollaborationCore

logger = logging.getLogger(__name__)


class WorkspaceConsumerConfig(ClientConfig):
    bridge_id: str


class WorkspaceConsumer(Consumer[Actor[WorkspaceConsumerConfig]]):
    """Reads every room a collaboration bridge mirrors, for its workspace.

    One per bridge (client type `bridge`), running in the one switch-core
    process that holds the bridge (`ownership.py`). Everything new in those
    rooms is handed to the bridge's `CollaborationCore`, which drops what came
    from the platform and posts the rest to it. Its actor is the bridge's own
    identity in the room; it writes nothing, because the people on the
    platform write through their own `HumanActor`s.

    It posts to several channels at once (`ROOMS_AT_ONCE`), each in order, so
    a channel the platform is slow with or throttling holds up only itself.
    A post the platform went on throttling is handed back to the transport
    (`DeliveryDeferred`) to be posted again later, ahead of the room's later
    messages, rather than counted as handled.
    """

    ROOMS_AT_ONCE = 8

    def __init__(
        self,
        *,
        actor: Actor[WorkspaceConsumerConfig],
        collaboration_core: CollaborationCore,
    ) -> None:
        super().__init__(actor=actor)
        self._collaboration_core = collaboration_core

    def held_from(self, room_id: str) -> int | None:
        """The first file of a multi-file message still waiting to be posted
        as one: progress stops before it, so whoever holds the bridge next
        posts the group."""
        return self._collaboration_core.held_from(room_id)

    async def on_message(self, room: RoomRef, event: InboundMessage) -> None:
        logger.debug(
            "[WORKSPACE-CONSUMER] on_message room=%s sender=%s",
            room.room_id,
            event.sender,
        )
        with (
            log_context(
                bridge="collaboration", platform=self._collaboration_core.bridge_type
            ),
            _deferred_while_throttled(),
        ):
            await self._collaboration_core.handle_outbound_message(room, event)

    async def on_media(self, room: RoomRef, event: InboundMedia) -> None:
        logger.debug(
            "[WORKSPACE-CONSUMER] on_media room=%s sender=%s",
            room.room_id,
            event.sender,
        )
        with (
            log_context(
                bridge="collaboration", platform=self._collaboration_core.bridge_type
            ),
            _deferred_while_throttled(),
        ):
            await self._collaboration_core.handle_outbound_media(room, event, self)

    async def on_command(self, room: RoomRef, event: CommandEvent) -> None:
        with (
            log_context(
                bridge="collaboration", platform=self._collaboration_core.bridge_type
            ),
            _deferred_while_throttled(),
        ):
            await self._collaboration_core.handle_outbound_command(room, event)


@contextmanager
def _deferred_while_throttled() -> Iterator[None]:
    """A post the platform went on throttling, nothing of which went out, is
    not handled yet: the transport hands it over again once the wait the
    platform asked for has passed."""
    try:
        yield
    except PlatformThrottled as throttled:
        raise DeliveryDeferred(throttled.retry_after) from throttled
