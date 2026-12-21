"""Lark's event socket: how the bridge hears Lark without a public address.

Lark offers a custom app two ways to receive its events: an HTTPS address Lark
calls, or a long connection the app opens to Lark. This is the second, as
Lark's own SDKs implement it. The app asks for a socket address with its ID and
secret, connects, and events arrive down the socket as they happen. Nothing
needs to be publicly reachable.

Frames are protocol buffers of one small message type (`Frame`, below), so
they are read and written here rather than through a protobuf library. A
frame is a *control* frame (a ping, or Lark's pong, which may carry new
timings) or a *data* frame carrying one event's JSON, possibly split over
several frames. Each event is answered on the same socket with the frame it
came in, its payload replaced by `{"code": 200}`; an event Lark is not told
arrived is sent again.

Lark sends each event down only one of an app's open sockets, chosen at
random. That is why one bridge holds an app (`claimed_workspace`) and only the
process holding the bridge opens this (`keeps_quiet_unless_listening`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from switch_core.bridges.collaboration.lark.client import LarkApiError, LarkClient

logger = logging.getLogger(__name__)

# `Frame.method`.
CONTROL = 0
DATA = 1

# How often to ping until Lark names its own interval, in seconds.
_DEFAULT_PING = 120.0

# Reconnecting: quickly after a blip, slowly against a Lark that keeps
# refusing, and never in lockstep with every other bridge that dropped at the
# same moment.
_BACKOFF_FIRST = 1.0
_BACKOFF_CAP = 60.0

# A socket counts as having worked, and the backoff starts over, once it has
# stayed open this long.
_STABLE_AFTER = 30.0

# What one frame may carry. Events are small and a large one is split over
# several frames; this is a ceiling against a misbehaving peer.
_MAX_FRAME = 4 * 1024 * 1024

# How long the parts of a split event are kept waiting for the rest.
_PARTS_KEPT = 10.0

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]
ConnectedHandler = Callable[[datetime | None], Awaitable[None]]
Connector = Callable[..., Any]


class FrameError(ValueError):
    """Bytes that are not a frame."""


@dataclass
class Frame:
    """`pbbp2.Frame`, the one message the socket carries.

    Field numbers are Lark's: SeqID 1, LogID 2, service 3, method 4,
    headers 5 (each a key 1 and value 2), payload_encoding 6, payload_type 7,
    payload 8, LogIDNew 9.
    """

    seq_id: int = 0
    log_id: int = 0
    service: int = 0
    method: int = 0
    headers: list[tuple[str, str]] = field(default_factory=list)
    payload_encoding: str = ""
    payload_type: str = ""
    payload: bytes = b""
    log_id_new: str = ""

    def header(self, key: str) -> str | None:
        for name, value in self.headers:
            if name == key:
                return value
        return None

    def encode(self) -> bytes:
        out = bytearray()
        _varint_field(out, 1, self.seq_id)
        _varint_field(out, 2, self.log_id)
        _varint_field(out, 3, self.service)
        _varint_field(out, 4, self.method)
        for key, value in self.headers:
            entry = bytearray()
            _bytes_field(entry, 1, key.encode())
            _bytes_field(entry, 2, value.encode())
            _bytes_field(out, 5, bytes(entry))
        if self.payload_encoding:
            _bytes_field(out, 6, self.payload_encoding.encode())
        if self.payload_type:
            _bytes_field(out, 7, self.payload_type.encode())
        if self.payload:
            _bytes_field(out, 8, self.payload)
        if self.log_id_new:
            _bytes_field(out, 9, self.log_id_new.encode())
        return bytes(out)

    @classmethod
    def decode(cls, data: bytes) -> Frame:
        frame = cls()
        for number, value in _fields(data):
            if number == 1 and isinstance(value, int):
                frame.seq_id = value
            elif number == 2 and isinstance(value, int):
                frame.log_id = value
            elif number == 3 and isinstance(value, int):
                frame.service = _int32(value)
            elif number == 4 and isinstance(value, int):
                frame.method = _int32(value)
            elif number == 5 and isinstance(value, bytes):
                key = value_ = ""
                for inner, part in _fields(value):
                    if inner == 1 and isinstance(part, bytes):
                        key = part.decode(errors="replace")
                    elif inner == 2 and isinstance(part, bytes):
                        value_ = part.decode(errors="replace")
                frame.headers.append((key, value_))
            elif number == 6 and isinstance(value, bytes):
                frame.payload_encoding = value.decode(errors="replace")
            elif number == 7 and isinstance(value, bytes):
                frame.payload_type = value.decode(errors="replace")
            elif number == 8 and isinstance(value, bytes):
                frame.payload = value
            elif number == 9 and isinstance(value, bytes):
                frame.log_id_new = value.decode(errors="replace")
        return frame


def _int32(value: int) -> int:
    """A varint read as protobuf's int32, which writes negatives in ten bytes."""
    value &= 0xFFFFFFFFFFFFFFFF
    return value - (1 << 64) if value >= 1 << 63 else value


def _write_varint(out: bytearray, value: int) -> None:
    value &= 0xFFFFFFFFFFFFFFFF
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return


def _varint_field(out: bytearray, number: int, value: int) -> None:
    _write_varint(out, number << 3)
    _write_varint(out, value)


def _bytes_field(out: bytearray, number: int, value: bytes) -> None:
    _write_varint(out, (number << 3) | 2)
    _write_varint(out, len(value))
    out.extend(value)


def _read_varint(data: bytes, at: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if at >= len(data) or shift > 63:
            raise FrameError("a varint runs past the end of the frame")
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
        shift += 7


def _fields(data: bytes) -> list[tuple[int, int | bytes]]:
    """Each field in a protobuf message, as (number, varint or bytes).

    Fixed-width fields, which `Frame` has none of, are stepped over.
    """
    found: list[tuple[int, int | bytes]] = []
    at = 0
    while at < len(data):
        key, at = _read_varint(data, at)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, at = _read_varint(data, at)
            found.append((number, value))
        elif wire == 2:
            length, at = _read_varint(data, at)
            if at + length > len(data):
                raise FrameError("a field runs past the end of the frame")
            found.append((number, data[at : at + length]))
            at += length
        elif wire == 1:
            at += 8
        elif wire == 5:
            at += 4
        else:
            raise FrameError(f"unknown wire type {wire}")
    return found


def is_secure_socket(url: str) -> bool:
    """Whether `url` is an encrypted socket address. It comes from Lark over
    HTTPS and carries the connection's ticket, so it is never dialled in the
    clear."""
    parts = urlsplit(url)
    return parts.scheme == "wss" and bool(parts.hostname)


class _Parts:
    """The parts of events split over several frames, until each is whole."""

    def __init__(self) -> None:
        self._waiting: dict[str, tuple[float, list[bytes | None]]] = {}

    def add(
        self, message_id: str, total: int, seq: int, payload: bytes
    ) -> bytes | None:
        now = time.monotonic()
        for key in [
            k for k, (at, _) in self._waiting.items() if now - at > _PARTS_KEPT
        ]:
            del self._waiting[key]
        if not 0 <= seq < total:
            raise FrameError(f"part {seq} of {total}")
        _, parts = self._waiting.setdefault(message_id, (now, [None] * total))
        if len(parts) != total:
            raise FrameError(f"event {message_id} changed its number of parts")
        parts[seq] = payload
        if any(part is None for part in parts):
            return None
        del self._waiting[message_id]
        return b"".join(part for part in parts if part is not None)


class LarkEventStream:
    """One app's event socket, kept open until `stop`.

    `on_event` is given each event's JSON envelope (`schema`, `header`,
    `event`) in the order Lark sent them; a failure inside it is logged and
    the socket carries on, since one unreadable event is no reason to stop
    hearing the rest. `on_connected` is told each time the socket is
    (re)opened, with when it last went down — None the first time — so the
    adapter can read back what it missed.
    """

    def __init__(
        self,
        client: LarkClient,
        *,
        on_event: EventHandler,
        on_connected: ConnectedHandler,
        connector: Connector = connect,
    ) -> None:
        self._client = client
        self._on_event = on_event
        self._on_connected = on_connected
        self._connector = connector
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._socket: ClientConnection | None = None
        self._service = 0
        self._ping_interval = _DEFAULT_PING
        self._parts = _Parts()
        self._side_tasks: set[asyncio.Task[None]] = set()
        # When the socket last went down, for the adapter's catch-up; None
        # before it was ever up.
        self.down_since: datetime | None = None

    @property
    def connected(self) -> bool:
        return self._socket is not None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stopping.clear()
            self._task = asyncio.create_task(self._run(), name="lark-event-socket")

    async def stop(self) -> None:
        self._stopping.set()
        socket = self._socket
        if socket is not None:
            with contextlib.suppress(Exception):
                await socket.close()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for side in list(self._side_tasks):
            side.cancel()

    def _configure(self, config: object) -> None:
        if isinstance(config, dict):
            ping = config.get("PingInterval")
            if isinstance(ping, int | float) and ping > 0:
                self._ping_interval = float(ping)

    async def _run(self) -> None:
        backoff = _BACKOFF_FIRST
        loop = asyncio.get_running_loop()
        while not self._stopping.is_set():
            opened_at: float | None = None
            try:
                endpoint = await self._client.socket_endpoint()
                self._configure(endpoint.get("ClientConfig"))
                address = str(endpoint["URL"])
                if not is_secure_socket(address):
                    raise LarkApiError(
                        "Lark named a socket address that is not wss://; not "
                        "connecting to it",
                        status=0,
                    )
                service = parse_qs(urlsplit(address).query).get("service_id", ["0"])
                self._service = int(service[0]) if service[0].isdigit() else 0
                async with self._connector(
                    address,
                    open_timeout=20,
                    ping_interval=None,
                    max_size=_MAX_FRAME,
                ) as socket:
                    self._socket = socket
                    logger.info("Lark event socket is open")
                    opened_at = loop.time()
                    self._spawn(self._on_connected(self.down_since))
                    pinger = asyncio.create_task(self._ping(socket))
                    try:
                        async for frame in socket:
                            await self._receive(socket, frame)
                    finally:
                        pinger.cancel()
                if not self._stopping.is_set():
                    logger.warning("Lark closed the event socket; reconnecting")
            except asyncio.CancelledError:
                raise
            except ConnectionClosed as exc:
                code = exc.rcvd.code if exc.rcvd is not None else None
                logger.warning(
                    "Lark event socket dropped (code %s); reconnecting", code
                )
            except LarkApiError as exc:
                if exc.unauthorized or exc.status == 403:
                    logger.error(
                        "Lark no longer accepts the app's ID and secret, so the "
                        "event socket cannot open: %s",
                        exc,
                    )
                    backoff = _BACKOFF_CAP
                else:
                    logger.warning("Could not open the Lark event socket: %s", exc)
            except (InvalidHandshake, OSError, TimeoutError) as exc:
                logger.warning("Could not reach the Lark event socket: %s", exc)
            except Exception:
                logger.exception("Lark event socket failed")
            finally:
                if self._socket is not None:
                    self.down_since = datetime.now(UTC)
                self._socket = None
                if opened_at is not None and loop.time() - opened_at >= _STABLE_AFTER:
                    backoff = _BACKOFF_FIRST
            if self._stopping.is_set():
                break
            delay = backoff * (0.5 + random.random() / 2)  # noqa: S311 - jitter, not security
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=delay)
            backoff = min(backoff * 2, _BACKOFF_CAP)

    async def _ping(self, socket: ClientConnection) -> None:
        """Ping at the interval Lark names; Lark closes a socket that stops."""
        while True:
            ping = Frame(
                service=self._service, method=CONTROL, headers=[("type", "ping")]
            )
            try:
                await socket.send(ping.encode())
            except ConnectionClosed:
                return
            await asyncio.sleep(self._ping_interval)

    async def _receive(self, socket: ClientConnection, raw: str | bytes) -> None:
        if isinstance(raw, str):
            logger.warning("Ignoring a Lark socket frame that is text, not a frame")
            return
        try:
            frame = Frame.decode(raw)
        except FrameError as exc:
            logger.warning("Ignoring an unreadable Lark socket frame: %s", exc)
            return
        kind = frame.header("type")
        if frame.method == CONTROL:
            if kind == "pong" and frame.payload:
                with contextlib.suppress(ValueError):
                    self._configure(json.loads(frame.payload))
            return
        if frame.method != DATA:
            return
        payload = frame.payload
        total = int(frame.header("sum") or "1")
        if total > 1:
            try:
                whole = self._parts.add(
                    frame.header("message_id") or "",
                    total,
                    int(frame.header("seq") or "0"),
                    frame.payload,
                )
            except (FrameError, ValueError) as exc:
                logger.warning("Ignoring a malformed part of a Lark event: %s", exc)
                return
            if whole is None:
                return
            payload = whole
        # Answered on receipt: Lark sends again an event it is not told
        # arrived within three seconds, and handling one can take longer.
        await self._acknowledge(socket, frame)
        if kind != "event":
            return
        try:
            envelope = json.loads(payload)
        except ValueError:
            logger.warning("Ignoring a Lark event that is not JSON")
            return
        if not isinstance(envelope, dict):
            return
        try:
            await self._on_event(envelope)
        except asyncio.CancelledError:
            raise
        except Exception:
            header = envelope.get("header")
            event_type = header.get("event_type") if isinstance(header, dict) else None
            logger.exception(
                "Failed to handle a Lark %s event", event_type or "unknown"
            )

    @staticmethod
    async def _acknowledge(socket: ClientConnection, frame: Frame) -> None:
        answer = Frame(
            seq_id=frame.seq_id,
            log_id=frame.log_id,
            service=frame.service,
            method=frame.method,
            headers=[*frame.headers, ("biz_rt", "0")],
            payload=json.dumps({"code": 200}).encode(),
            log_id_new=frame.log_id_new,
        )
        with contextlib.suppress(ConnectionClosed):
            await socket.send(answer.encode())

    def _spawn(self, work: Awaitable[None]) -> None:
        async def guarded() -> None:
            try:
                await work
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Lark reconnect handling failed")

        task = asyncio.create_task(guarded())
        self._side_tasks.add(task)
        task.add_done_callback(self._side_tasks.discard)
