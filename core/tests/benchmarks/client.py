"""A minimal agent controller client, for the harness's own checks.

This is not the workload. The workload is a real host process, spawned by the
benchmark's Node entrypoint, because the connection model is the subject of the
measurement and a Python stand-in would have a different one. What this is for
is proving the harness itself works — that the server serves, that a stream
delivers, and that the instrumentation points fire — without needing the whole
Node side up first.

It speaks only the part of the controller protocol those checks need: open the
controller's connection, attach its WebSocket, answer the server's pings with
how far each agent's events have been read, read frames.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import websockets


@dataclass(frozen=True, slots=True)
class StreamFrame:
    event: str
    data: dict[str, Any]


class ControllerConnection:
    """One controller's connection over its WebSocket, answering the server's
    pings. Its agents' events arrive as `agent.event` frames."""

    def __init__(self, *, base_url: str, controller_id: str, access_token: str) -> None:
        self._base_url = base_url
        self._controller_id = controller_id
        self._headers = {"Authorization": f"Bearer {access_token}"}
        self._frames: asyncio.Queue[StreamFrame] = asyncio.Queue()
        self._cursors: dict[str, int] = {}
        self._reader: asyncio.Task[None] | None = None
        self._opened = asyncio.Event()
        self._failure: BaseException | None = None

    async def open(self, timeout: float) -> None:
        """Open the connection and attach its socket. Returns once the
        stream's first frame, `connection_state`, has arrived."""
        async with httpx.AsyncClient(
            base_url=self._base_url, timeout=timeout
        ) as client:
            opened = await client.post(
                f"/v1/controllers/{self._controller_id}/connection",
                json={"cursors": {}, "client": "switch-bench"},
                headers=self._headers,
            )
        if opened.status_code != 201:
            raise RuntimeError(
                f"controller {self._controller_id}'s connection was refused: "
                f"{opened.status_code} {opened.text}"
            )
        body = opened.json()
        self._reader = asyncio.create_task(
            self._read(body["connection_id"], body["generation"])
        )
        try:
            await asyncio.wait_for(self._opened.wait(), timeout)
        except TimeoutError:
            await self.close()
            raise
        if self._failure is not None:
            raise self._failure

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except asyncio.CancelledError:
                pass

    async def next_frame(self, event: str, timeout: float) -> StreamFrame:
        """The next frame of a given type, discarding pings and others.

        Raises on timeout rather than returning None: every caller here is
        asserting that something was delivered, and a None would turn a
        delivery failure into a different assertion failure two lines later.
        """
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                raise TimeoutError(
                    f"no {event!r} frame on controller {self._controller_id}'s "
                    f"connection within {timeout}s"
                )
            frame = await asyncio.wait_for(self._frames.get(), remaining)
            if frame.event == event:
                return frame

    async def next_agent_event(
        self, agent_id: str, event_type: str, timeout: float
    ) -> dict[str, Any]:
        """The next event of `event_type` for one of the controller's agents:
        the event as the agent's own stream would have carried it."""
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            frame = await self.next_frame("agent.event", max(remaining, 0.0))
            event = frame.data["event"]
            if frame.data["agent_id"] == agent_id and event.get("type") == event_type:
                return dict(event)

    async def _read(self, connection_id: str, generation: int) -> None:
        query = urlencode({"connection_id": connection_id, "generation": generation})
        url = (
            self._base_url.replace("http", "ws", 1)
            + f"/v1/controllers/{self._controller_id}/connection/ws?{query}"
        )
        try:
            async with websockets.connect(
                url, additional_headers=self._headers
            ) as socket:
                async for raw in socket:
                    message = json.loads(raw)
                    event = message.get("event")
                    data = message.get("data") or {}
                    if event in ("refused", "evicted"):
                        self._failure = RuntimeError(f"connection {event}: {data}")
                        self._opened.set()
                        return
                    self._opened.set()
                    if event == "ping":
                        # The heartbeat: the answer is what keeps the
                        # connection, and every agent on it, alive.
                        await socket.send(
                            json.dumps({"type": "pong", "cursors": self._cursors})
                        )
                        continue
                    if event == "agent.event":
                        self._cursors[data["agent_id"]] = data["seq"]
                    await self._frames.put(StreamFrame(event=event, data=data))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced through open()/next_frame
            self._failure = exc
            self._opened.set()
