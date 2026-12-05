"""A `MessageTransport` double for tests that need a client without a server.

Every test that used to attach a fake nio client attaches one of these
instead, so the thing under test talks to the port rather than to Matrix.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from switch_core.attachments import ATTACHMENT_GROUP_KEY
from switch_core.transport import (
    DownloadResult,
    HistoryPage,
    InboundEvent,
    MessageFormat,
    SendResult,
    TransportError,
    TransportHandlers,
    UploadResult,
)
from switch_core.transport.cursors import DeliveryProgress


class FakeTransport:
    """Records what was sent and replays what it was primed with."""

    def __init__(
        self,
        *,
        joined: list[str] | None = None,
        upload_uri: str = "mxc://fake/abc",
        history: HistoryPage | None = None,
        download: DownloadResult | None = None,
        fail_send: str | None = None,
    ) -> None:
        self._joined = joined if joined is not None else []
        self._upload_uri = upload_uri
        self._history = history or HistoryPage(events=[], next_token=None)
        self._download = download or DownloadResult(body=b"", content_type="text/plain")
        self._fail_send = fail_send

        self.admitted: list[str | None] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_events: list[tuple[str, str, dict[str, object]]] = []
        self.sent_media: list[dict[str, Any]] = []
        self.uploads: list[tuple[bytes, str, str]] = []
        self.typing: list[tuple[str, bool]] = []
        self.joins: list[str] = []
        self.display_names: list[str] = []
        self.handlers = TransportHandlers()
        self.connected = False
        self.closed = False
        self.events_by_id: dict[str, InboundEvent] = {}
        self.next_event_id = 0
        # This client's keyed sends: a second send under a key is the first
        # one, as the real port does per sending client.
        self.sent_keys: dict[str, SendResult] = {}

    # ── Session ───────────────────────────────────────────────────────────────

    @property
    def session_state(self) -> dict[str, str | None]:
        return {"access_token": "fake-token", "device_id": "FAKEDEVICE"}

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.closed = True

    async def relogin(self) -> None:
        self.connected = True

    def register_handlers(self, handlers: TransportHandlers) -> None:
        self.handlers = handlers

    async def receive_forever(
        self,
        progress: DeliveryProgress,
        *,
        row_types: frozenset[str] | None = None,
        rooms_at_once: int = 1,
    ) -> None:
        return None

    def held_back_released(self, room_id: str) -> None:
        return None

    async def wait_receiving(self, timeout: float) -> bool:
        return True

    # ── Outbound ──────────────────────────────────────────────────────────────

    def admit_message(self, authored: str | None, room_id: str) -> None:
        self.admitted.append(authored)

    async def admit_media(self, sizes: Sequence[int]) -> None:
        return None

    def _next_id(self) -> str:
        self.next_event_id += 1
        return f"$fake{self.next_event_id}"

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
        if self._fail_send:
            raise TransportError(self._fail_send)
        if client_txn_id is not None and client_txn_id in self.sent_keys:
            return self.sent_keys[client_txn_id]
        self.sent_messages.append(
            {
                "room_id": room_id,
                "body": body,
                "sender_name": sender_name,
                "metered": metered,
                "format": format,
                "mentions": mentions,
                "thread_root_id": thread_root_id,
                "extra_content": extra_content,
                "authored": authored,
                "client_txn_id": client_txn_id,
            }
        )
        content: dict[str, object] = {
            "msgtype": "m.text",
            "body": body,
            "sender_name": sender_name,
        }
        if extra_content:
            content.update(extra_content)
        if thread_root_id is not None:
            content["m.relates_to"] = {
                "rel_type": "m.thread",
                "event_id": thread_root_id,
            }
        result = SendResult(
            event_id=self._next_id(),
            event_type="m.room.message",
            content=content,
        )
        if client_txn_id is not None:
            self.sent_keys[client_txn_id] = result
        return result

    async def sent_under(self, room_id: str, client_txn_id: str) -> str | None:
        sent = self.sent_keys.get(client_txn_id)
        return sent.event_id if sent is not None else None

    async def send_event(
        self, room_id: str, event_type: str, content: dict[str, object]
    ) -> SendResult:
        if self._fail_send:
            raise TransportError(self._fail_send)
        self.sent_events.append((room_id, event_type, content))
        return SendResult(
            event_id=self._next_id(), event_type=event_type, content=content
        )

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
        if self._fail_send:
            raise TransportError(self._fail_send)
        self.sent_media.append(
            {
                "room_id": room_id,
                "uri": uri,
                "filename": filename,
                "mimetype": mimetype,
                "size": size,
                "sender_name": sender_name,
                "metered": metered,
                "msgtype": msgtype,
                "caption": caption,
                "thread_root_id": thread_root_id,
                "group": group,
                "extra_content": extra_content,
                "authored": authored,
            }
        )
        content: dict[str, object] = {
            "msgtype": msgtype,
            "body": caption if caption else filename,
            "url": uri,
            "info": {"mimetype": mimetype, "size": size},
            "sender_name": sender_name,
        }
        if extra_content:
            content.update(extra_content)
        if caption:
            content["filename"] = filename
        if group is not None:
            content[ATTACHMENT_GROUP_KEY] = group
        if thread_root_id is not None:
            content["m.relates_to"] = {
                "rel_type": "m.thread",
                "event_id": thread_root_id,
            }
        return SendResult(
            event_id=self._next_id(),
            event_type="m.room.message",
            content=content,
        )

    async def upload_media(
        self, data: bytes, content_type: str, filename: str
    ) -> UploadResult:
        self.uploads.append((data, content_type, filename))
        return UploadResult(uri=self._upload_uri)

    async def download_media(self, uri: str) -> DownloadResult:
        return self._download

    async def set_typing(self, room_id: str, is_typing: bool) -> None:
        self.typing.append((room_id, is_typing))

    # ── History ───────────────────────────────────────────────────────────────

    async def get_event(self, room_id: str, event_id: str) -> InboundEvent | None:
        return self.events_by_id.get(event_id)

    async def read_history(
        self, room_id: str, *, start: str | None, limit: int
    ) -> HistoryPage:
        return self._history

    # ── Rooms ─────────────────────────────────────────────────────────────────

    async def join_room(self, room_id: str) -> bool:
        self.joins.append(room_id)
        self._joined.append(room_id)
        return True

    async def joined_rooms(self) -> list[str]:
        return list(self._joined)

    async def set_display_name(self, display_name: str) -> None:
        self.display_names.append(display_name)
