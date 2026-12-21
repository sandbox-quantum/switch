"""The Lark event socket against a real WebSocket server on localhost.

Lark's socket-address endpoint is faked over `httpx.MockTransport` and names a
local socket; the socket is a real `websockets` server speaking Lark's
protocol-buffer frames. The frames' bytes are pinned against what Lark's own
SDK serialises, so the hand-written codec cannot drift from it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import Any

import httpx
import pytest
from websockets.asyncio.server import ServerConnection, serve

from switch_core.bridges.collaboration.lark import socket as lark_socket
from switch_core.bridges.collaboration.lark.client import LarkClient
from switch_core.bridges.collaboration.lark.socket import (
    CONTROL,
    DATA,
    Frame,
    FrameError,
    LarkEventStream,
    is_secure_socket,
)

# Serialised by the protobuf `Frame` class in Lark's Python SDK
# (`lark_oapi.ws.pb.pbbp2_pb2`): an event frame, and the ping its client sends.
SDK_EVENT_FRAME = bytes.fromhex(
    "08ac0210858080808020180720012a0d0a047479706512056576656e742a110a0a6d6573"
    "736167655f696412036d2d312a080a0373756d1201312a080a037365711201302a0d0a08"
    "74726163655f696412017442107b22736368656d61223a22322e30227d4a036c6964"
)
SDK_PING_FRAME = bytes.fromhex("08001000180720002a0c0a0474797065120470696e67")


# ── Frames ───────────────────────────────────────────────────────────────────


def test_a_frame_lark_sends_is_read_field_for_field() -> None:
    frame = Frame.decode(SDK_EVENT_FRAME)
    assert (frame.seq_id, frame.log_id, frame.service, frame.method) == (
        300,
        2**40 + 5,
        7,
        DATA,
    )
    assert frame.header("type") == "event"
    assert frame.header("message_id") == "m-1"
    assert frame.payload == b'{"schema":"2.0"}'
    assert frame.log_id_new == "lid"


def test_frames_are_written_byte_for_byte_as_lark_writes_them() -> None:
    assert Frame.decode(SDK_EVENT_FRAME).encode() == SDK_EVENT_FRAME
    ping = Frame(service=7, method=CONTROL, headers=[("type", "ping")])
    assert ping.encode() == SDK_PING_FRAME


def test_a_negative_service_survives_the_round_trip() -> None:
    assert Frame.decode(Frame(service=-2, method=DATA).encode()).service == -2


def test_bytes_that_are_not_a_frame_are_refused() -> None:
    with pytest.raises(FrameError):
        Frame.decode(b"\x42\x7f")  # a field that runs past the end
    with pytest.raises(FrameError):
        Frame.decode(b"\x0b")  # a wire type protobuf does not have


def test_only_an_encrypted_socket_is_dialled() -> None:
    assert is_secure_socket("wss://msg-frontier.example.com/ws/v2?device_id=1")
    assert not is_secure_socket("ws://msg-frontier.example.com/ws/v2")
    assert not is_secure_socket("https://open.larksuite.com/")


# ── The stream ───────────────────────────────────────────────────────────────


async def _until(check: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)


def _event(event_type: str, event: dict[str, Any], **headers: str) -> Frame:
    envelope = {
        "schema": "2.0",
        "header": {"event_id": "e-1", "event_type": event_type},
        "event": event,
    }
    return Frame(
        seq_id=1,
        log_id=2,
        service=7,
        method=DATA,
        headers=[
            ("type", "event"),
            ("message_id", "frame-1"),
            ("sum", "1"),
            ("seq", "0"),
            *headers.items(),
        ],
        payload=json.dumps(envelope).encode(),
    )


class Server:
    """A local socket that behaves like Lark's, scripted per connection."""

    def __init__(self) -> None:
        self.url = ""
        self.connections = 0
        self.received: list[Frame] = []
        self.scripts: list[Callable[[ServerConnection], Any]] = []

    async def handler(self, connection: ServerConnection) -> None:
        self.connections += 1
        script = self.scripts[min(self.connections, len(self.scripts)) - 1]
        reader = asyncio.create_task(self._read(connection))
        try:
            await script(connection)
        finally:
            reader.cancel()

    async def _read(self, connection: ServerConnection) -> None:
        async for raw in connection:
            assert isinstance(raw, bytes)
            self.received.append(Frame.decode(raw))

    def answers(self) -> list[Frame]:
        return [f for f in self.received if f.method == DATA]

    def pings(self) -> list[Frame]:
        return [
            f
            for f in self.received
            if f.method == CONTROL and f.header("type") == "ping"
        ]


@pytest.fixture
async def server() -> AsyncIterator[Server]:
    fake = Server()
    async with serve(fake.handler, "127.0.0.1", 0) as running:
        port = next(iter(running.sockets)).getsockname()[1]
        fake.url = f"ws://127.0.0.1:{port}/ws/v2?device_id=d-1&service_id=7"
        yield fake


@pytest.fixture(autouse=True)
def local_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lark_socket, "_BACKOFF_FIRST", 0.01)
    monkeypatch.setattr(
        lark_socket, "is_secure_socket", lambda url: url.startswith("ws://127.0.0.1:")
    )


class Endpoint:
    """Lark's socket-address endpoint."""

    def __init__(self, socket_url: str) -> None:
        self.socket_url = socket_url
        self.asked: list[dict[str, Any]] = []
        self.refuse_with: int | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/callback/ws/endpoint"
        self.asked.append(json.loads(request.content))
        if self.refuse_with is not None:
            return httpx.Response(200, json={"code": self.refuse_with, "msg": "no"})
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "URL": self.socket_url,
                    "ClientConfig": {"PingInterval": 120, "ReconnectInterval": 120},
                },
            },
        )


def _stream(
    endpoint: Endpoint,
    events: list[dict[str, Any]],
    connected: list[datetime | None],
) -> LarkEventStream:
    http = httpx.AsyncClient(transport=httpx.MockTransport(endpoint))
    client = LarkClient("cli_test", "secret-test", "lark", http)

    async def on_event(envelope: dict[str, Any]) -> None:
        events.append(envelope)

    async def on_connected(down_since: datetime | None) -> None:
        connected.append(down_since)

    return LarkEventStream(client, on_event=on_event, on_connected=on_connected)


async def test_an_event_is_handed_on_and_answered_with_its_own_frame(
    server: Server,
) -> None:
    async def script(connection: ServerConnection) -> None:
        await connection.send(_event("im.message.receive_v1", {"n": 1}).encode())
        await connection.wait_closed()

    server.scripts = [script]
    endpoint = Endpoint(server.url)
    events: list[dict[str, Any]] = []
    connected: list[datetime | None] = []
    stream = _stream(endpoint, events, connected)
    stream.start()
    try:
        await _until(lambda: bool(events) and bool(server.answers()))
    finally:
        await stream.stop()

    assert endpoint.asked == [{"AppID": "cli_test", "AppSecret": "secret-test"}]
    assert events[0]["event"] == {"n": 1}
    assert connected == [None]
    [answer] = server.answers()
    assert (answer.seq_id, answer.log_id, answer.service) == (1, 2, 7)
    assert answer.header("message_id") == "frame-1"
    assert json.loads(answer.payload) == {"code": 200}
    # Pinged straight away, with the service id the address named.
    assert server.pings() and server.pings()[0].service == 7


async def test_an_event_split_over_frames_is_handed_on_whole_and_once(
    server: Server,
) -> None:
    whole = _event("im.message.receive_v1", {"text": "x" * 50}).payload
    half = len(whole) // 2

    async def script(connection: ServerConnection) -> None:
        for seq, piece in enumerate((whole[:half], whole[half:])):
            frame = _event("ignored", {})
            frame.headers = [
                ("type", "event"),
                ("message_id", "split-1"),
                ("sum", "2"),
                ("seq", str(seq)),
            ]
            frame.payload = piece
            await connection.send(frame.encode())
        await connection.wait_closed()

    server.scripts = [script]
    events: list[dict[str, Any]] = []
    stream = _stream(Endpoint(server.url), events, [])
    stream.start()
    try:
        await _until(lambda: bool(events))
        await asyncio.sleep(0.05)
    finally:
        await stream.stop()

    assert len(events) == 1
    assert events[0]["event"] == {"text": "x" * 50}
    assert len(server.answers()) == 1


async def test_a_dropped_socket_reconnects_and_says_when_it_went_down(
    server: Server,
) -> None:
    async def drop(connection: ServerConnection) -> None:
        await connection.close()

    async def stay(connection: ServerConnection) -> None:
        await connection.wait_closed()

    server.scripts = [drop, stay]
    connected: list[datetime | None] = []
    stream = _stream(Endpoint(server.url), [], connected)
    stream.start()
    try:
        await _until(lambda: len(connected) == 2)
    finally:
        await stream.stop()

    assert connected[0] is None
    assert isinstance(connected[1], datetime)


async def test_one_unreadable_event_does_not_stop_the_rest(server: Server) -> None:
    async def script(connection: ServerConnection) -> None:
        bad = _event("x", {})
        bad.payload = b"not json"
        await connection.send(bad.encode())
        await connection.send(_event("im.message.receive_v1", {"n": 2}).encode())
        await connection.wait_closed()

    server.scripts = [script]
    events: list[dict[str, Any]] = []
    stream = _stream(Endpoint(server.url), events, [])
    stream.start()
    try:
        await _until(lambda: bool(events))
    finally:
        await stream.stop()
    assert events[0]["event"] == {"n": 2}


async def test_a_refused_app_keeps_trying_without_connecting(server: Server) -> None:
    endpoint = Endpoint(server.url)
    endpoint.refuse_with = 1000040343
    stream = _stream(endpoint, [], [])
    stream.start()
    try:
        await _until(lambda: len(endpoint.asked) >= 2)
    finally:
        await stream.stop()
    assert server.connections == 0
