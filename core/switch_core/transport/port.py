"""The message-transport port.

`MessageTransport` is the whole contract between Switch and whatever carries
its messages. Implementations live beside this module; nothing outside the
`switch_core.transport` package may import a transport library directly.

The contract is deliberately narrow and derived from what callers actually do:
send a message, send a typed event, move media, read history back, and receive
events. Operations raise `TransportError` on failure instead of returning an
error object.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from switch_core.transport.types import (
    DownloadResult,
    HistoryPage,
    MessageFormat,
    SendResult,
    UploadResult,
)

if TYPE_CHECKING:
    from switch_core.transport.cursors import DeliveryProgress

Handler = Callable[[Any, Any], Awaitable[None]]
# Given a room's transport id, the lowest room position whose effect the
# client has not made yet, or None when it holds nothing back.
HeldFrom = Callable[[str], int | None]


@dataclass
class TransportHandlers:
    """Inbound callbacks a client registers with its transport.

    Each is optional so a client only pays for the events it cares about. The
    transport decides how to bind them; the client never names an event class.
    """

    on_message: Handler | None = None
    on_media: Handler | None = None
    on_reaction: Handler | None = None
    on_member_event: Handler | None = None
    on_custom_event: Handler | None = None
    on_invite: Handler | None = None
    # The other half of `on_invite`. The transport has already stopped reading
    # the room by the time this fires; it is for whatever downstream still
    # holds the room's events, which the transport knows nothing about.
    on_removed: Handler | None = None
    # Rows a client has been handed but not acted on yet, such as the files of
    # a multi-file message waiting for the rest. Progress is not recorded past
    # them, so the next reader of the client handles them if this one stops
    # first.
    held_from: HeldFrom | None = None


@runtime_checkable
class MessageTransport(Protocol):
    """Carries messages between Switch and its participants."""

    # ── Session ───────────────────────────────────────────────────────────────

    async def connect(self) -> None:
        """Prepare the connection for use."""
        ...

    async def close(self) -> None:
        """Release the connection. Safe to call when never connected."""
        ...

    def register_handlers(self, handlers: TransportHandlers) -> None:
        """Bind inbound callbacks. Call before `receive_forever`."""
        ...

    async def receive_forever(
        self,
        progress: DeliveryProgress,
        *,
        row_types: frozenset[str] | None = None,
        rooms_at_once: int = 1,
    ) -> None:
        """Deliver inbound events to the registered handlers until closed,
        starting each room where `progress` says and recording through it how
        far the client got. With `row_types`, only events of those types.
        Each room's events are handed over in order, one at a time; up to
        `rooms_at_once` rooms are handed over at once. A handler that raises
        `DeliveryDeferred` is handed its event again later, before the room's
        later ones."""
        ...

    def held_back_released(self, room_id: str) -> None:
        """The client acted on rows of `room_id` it had been holding back
        (`TransportHandlers.held_from`): record the progress waiting on them."""
        ...

    async def wait_receiving(self, timeout: float) -> bool:
        """Block until `receive_forever` is taking events and will hear an
        invite to a new room, up to `timeout` seconds. False on timeout."""
        ...

    # ── Outbound ──────────────────────────────────────────────────────────────

    def admit_message(self, authored: str | None, room_id: str) -> None:
        """Let this connection's participant send one message into `room_id`
        (its transport id), of which they wrote `authored` (None for files
        alone), or raise why not: `MessageTooLong`, or `SendRateLimited` once
        their allowance, or the room's or the workspace's ceiling, is spent
        (`send_limits.py`, `send_ceilings.py`).

        Called once per message where it enters Switch, before Switch Trust
        reads it or a file of it is stored, so a refused message costs
        neither. Every metered send is admitted first: the send holds the
        rows to the length limit again and takes nothing more from the
        allowance."""
        ...

    async def admit_media(self, sizes: Sequence[int]) -> None:
        """Let this connection's participant store one post's files, of
        `sizes` bytes, or raise why not: `MediaPostTooLarge`,
        `WorkspaceMediaFull` or `MediaRateLimited` (`media_limits.py`).
        Called once per post with files, after `admit_message` and before
        any of its files is stored."""
        ...

    async def send_message(
        self,
        room_id: str,
        body: str,
        *,
        sender_name: str,
        metered: bool,
        format: MessageFormat = "text",
        mentions: list[str] | None = None,
        thread_root_id: str | None = None,
        extra_content: dict[str, object] | None = None,
        authored: str | None = None,
        client_txn_id: str | None = None,
    ) -> SendResult:
        """Post a text message. Raises `TransportError` if it is not accepted.

        `client_txn_id`, when given, is the sender's key for this message: a
        second send under the same key from the same client returns the first
        message's result and posts nothing.

        `metered` says whether the message counts toward the tenant's usage. It
        is false for what Switch posts on a participant's behalf — greetings,
        command replies, automatic refusals — which the participant never chose
        to say. It is an argument rather than something read from the content,
        because a sender controls the content.

        `authored` is what the sender wrote, where Switch has written into
        `body` too (a Switch Trust note, a line for a file it could not relay)
        or changed it (a redaction). A metered message is held to the length
        limit on that, not on `body` (`send_limits.py`). None when `body` is
        all the sender's. A metered message was admitted first
        (`admit_message`).
        """
        ...

    async def sent_under(self, room_id: str, client_txn_id: str) -> str | None:
        """The event id this client already sent under `client_txn_id`, if any:
        what a second send under the key would return, without sending."""
        ...

    async def send_event(
        self,
        room_id: str,
        event_type: str,
        content: dict[str, object],
    ) -> SendResult:
        """Post a typed non-message event, e.g. a `com.switch.*` payload."""
        ...

    async def send_media(
        self,
        room_id: str,
        uri: str,
        filename: str,
        mimetype: str,
        size: int,
        *,
        sender_name: str,
        metered: bool,
        msgtype: str,
        caption: str | None = None,
        thread_root_id: str | None = None,
        group: dict[str, object] | None = None,
        extra_content: dict[str, object] | None = None,
        authored: str | None = None,
    ) -> SendResult:
        """Post an event pointing at an already-uploaded `uri`.

        `group` marks this as one part of a multi-attachment message —
        `{"id": ..., "index": i, "total": n}` — for transports that cannot
        carry several files on one event. `metered`, `extra_content` and
        `authored` (what the sender wrote of the caption) are as for
        `send_message`.
        """
        ...

    async def upload_media(
        self, data: bytes, content_type: str, filename: str
    ) -> UploadResult:
        """Store bytes and return the handle to reference them by."""
        ...

    async def download_media(self, uri: str) -> DownloadResult:
        """Retrieve bytes for a handle returned by `upload_media`."""
        ...

    async def set_typing(self, room_id: str, is_typing: bool) -> None:
        """Signal composing state. Best-effort: never raises."""
        ...

    # ── History ───────────────────────────────────────────────────────────────

    async def get_event(self, room_id: str, event_id: str) -> Any | None:
        """Fetch one event by id, or None when it cannot be retrieved."""
        ...

    async def read_history(
        self, room_id: str, *, start: str | None, limit: int
    ) -> HistoryPage:
        """Read one page of history backwards from `start`."""
        ...

    # ── Rooms ─────────────────────────────────────────────────────────────────

    async def join_room(self, room_id: str) -> bool:
        """Join a room. Returns whether the join was accepted."""
        ...

    async def joined_rooms(self) -> list[str]:
        """Rooms this connection is currently a member of."""
        ...

    async def set_display_name(self, display_name: str) -> None:
        """Change the name this connection shows under."""
        ...
