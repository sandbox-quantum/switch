"""The traffic between the fake agents, and what each of them does with it.

Every agent runs behind an agent controller (controllers.py): it has no key
and no socket of its own, posts and reads with its controller's token, and
receives its events on the controller's stream. `Agent` is what all of them
share: the messages it is asked to post, and what it does with a delivery,
which is nothing unless the traffic asks it to read a room's context.

A message's text starts `lt:<token>:`; a receiver that sees one of its own
run's tokens records the time from the send to its arrival.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field

import httpx
from seed import RequestIds, SeededAgent
from workload import Send, payload, rng_for

TOKEN = re.compile(r"lt:([A-Za-z0-9._-]+):")


@dataclass
class Message:
    token: str
    phase: str
    room: str
    sender: str
    size: int
    sent: float  # monotonic, when the POST went out
    expected: int  # connected members other than the sender, at send time
    acked: float | None = None
    status: int | None = None
    latencies: list[float] = field(default_factory=list)  # seconds, send to receive


@dataclass
class Stats:
    phase: str = "setup"
    messages: dict[str, Message] = field(default_factory=dict)
    # The same messages and events by window, so reading one window's never
    # goes through every window before it.
    by_phase: dict[str, list[Message]] = field(
        default_factory=lambda: defaultdict(list)
    )
    seen: set[tuple[str, str]] = field(default_factory=set)
    send_errors: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    reads: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    read_errors: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    events: list[dict] = field(default_factory=list)  # connects, drops, refusals, gaps
    events_by_phase: dict[str, list[dict]] = field(
        default_factory=lambda: defaultdict(list)
    )
    lag_max: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    # Console windows' sidebar re-reads (consoles.py), by the window they
    # started in: how long each took, and its requests and failed requests.
    console_refreshes: dict[str, list[float]] = field(
        default_factory=lambda: defaultdict(list)
    )
    console_requests: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    console_errors: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    # Each answered Console request's time, by window and by what it read:
    # "rooms" (the room list) or "agents" (agents' rooms, either way).
    console_reads: dict[tuple[str, str], list[float]] = field(
        default_factory=lambda: defaultdict(list)
    )

    def console_refresh(
        self, phase: str, seconds: float, requests: int, errors: int
    ) -> None:
        self.console_refreshes[phase].append(seconds)
        self.console_requests[phase] += requests
        self.console_errors[phase] += errors

    def add(self, msg: Message) -> None:
        self.messages[msg.token] = msg
        self.by_phase[msg.phase].append(msg)

    def event(self, kind: str, agent: str, **kw) -> None:
        e = {"t": time.time(), "phase": self.phase, "kind": kind, "agent": agent, **kw}
        self.events.append(e)
        self.events_by_phase[self.phase].append(e)


class Agent:
    """One agent's part in the traffic. A subclass connects it (`start`, and
    `connected` set once it is) and says how it authenticates (`auth`).

    It receives only the messages that address it, so its messages @-mention
    the room's other members, as a person would to bring their agents in."""

    def __init__(
        self,
        seeded: SeededAgent,
        rooms: list[str],
        ids: RequestIds,
        stats: Stats,
        http: httpx.AsyncClient,
        read_fraction: float,
        seed: int,
    ) -> None:
        self.s = seeded
        self.rooms = rooms
        self.ids = ids
        self.stats = stats
        self.http = http
        self.read_fraction = read_fraction
        self.seed = seed
        self.connected = asyncio.Event()
        self.task: asyncio.Task | None = None

    @property
    def auth(self) -> dict[str, str]:
        raise NotImplementedError

    def start(self) -> None:
        raise NotImplementedError

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.connected.clear()

    def _on_event(self, data: dict) -> None:
        now = time.monotonic()
        m = TOKEN.search(_text(data))
        if not m:
            return
        token = m.group(1)
        msg = self.stats.messages.get(token)
        if (
            msg is None
            or msg.sender == self.s.id
            or (token, self.s.id) in self.stats.seen
        ):
            return
        self.stats.seen.add((token, self.s.id))
        msg.latencies.append(now - msg.sent)
        if (
            self.read_fraction > 0
            and rng_for(self.seed, "read", token, self.s.index).random()
            < self.read_fraction
        ):
            asyncio.create_task(self.read_context(msg.room, msg.phase))

    async def read_context(self, room: str, phase: str) -> None:
        t = time.monotonic()
        status, detail = await self.read(room)
        if status == 200:
            self.stats.reads[phase].append(time.monotonic() - t)
        else:
            self.stats.read_errors[phase] += 1
            self.stats.event("read_error", self.s.name, status=status, detail=detail)

    async def read(self, room: str) -> tuple[int, str]:
        """One `read_context` of `room`: the status, -1 when nothing came back,
        and what was said about a failure."""
        try:
            r = await self.http.post(
                f"/agents/{self.s.id}/ops/read_context",
                headers={**self.auth, "X-Request-Id": self.ids.next()},
                json={"room_id": room, "limit": 20},
            )
        except httpx.HTTPError as exc:
            return -1, type(exc).__name__
        return r.status_code, "" if r.status_code == 200 else r.text[:200]

    async def post(self, room: str, content: str) -> int:
        """Post `content` to `room`: the status, -1 when nothing came back."""
        try:
            r = await self.http.post(
                f"/agents/{self.s.id}/message",
                headers={**self.auth, "X-Request-Id": self.ids.next()},
                json={"room_id": room, "content": content},
            )
        except httpx.HTTPError as exc:
            self.stats.event("send_error", self.s.name, why=type(exc).__name__)
            return -1
        return r.status_code


def _text(data: dict) -> str:
    """Where a room message's text is, across frame shapes: the body or
    content field when there is one, the whole frame otherwise."""
    for path in (("payload", "body"), ("body",), ("content",), ("message", "body")):
        v: object = data
        for k in path:
            v = v.get(k) if isinstance(v, dict) else None
        if isinstance(v, str):
            return v
    return json.dumps(data)


async def play(
    schedule: list[Send],
    agents: list[Agent],
    room_ids: list[str],
    membership: list[list[int]],
    stats: Stats,
    run_id: str,
    phase: str,
    stop: asyncio.Event,
) -> None:
    """Post the schedule's messages at their times. Records how far behind
    schedule the harness itself fell (`lag_max`): when that grows past a few
    hundred milliseconds the client, not the server, is the limit."""
    t0 = time.monotonic()
    tasks: list[asyncio.Task] = []
    for n, send in enumerate(schedule):
        delay = t0 + send.at - time.monotonic()
        if delay > 0:
            try:
                await asyncio.wait_for(stop.wait(), delay)
                break
            except TimeoutError:
                pass
        elif stop.is_set():
            break
        stats.lag_max[phase] = max(stats.lag_max[phase], -delay if delay < 0 else 0.0)
        tasks.append(
            asyncio.create_task(
                _post(send, n, agents, room_ids, membership, stats, run_id, phase)
            )
        )
    await asyncio.gather(*tasks, return_exceptions=True)


async def _post(
    send: Send,
    n: int,
    agents: list[Agent],
    room_ids: list[str],
    membership: list[list[int]],
    stats: Stats,
    run_id: str,
    phase: str,
) -> None:
    sender = agents[send.sender]
    token = f"{run_id}.{phase.replace('@', '.')}.{n}"
    expected = sum(
        1
        for a in membership[send.room]
        if a != send.sender and a < len(agents) and agents[a].connected.is_set()
    )
    msg = Message(
        token,
        phase,
        room_ids[send.room],
        sender.s.id,
        send.size,
        time.monotonic(),
        expected,
    )
    stats.add(msg)
    names = (
        agents[a].s.name
        for a in membership[send.room]
        if a != send.sender and a < len(agents)
    )
    content = " ".join(f"@{n}" for n in names) + " " + payload(token, send.size)
    msg.status = await sender.post(msg.room, content)
    msg.acked = time.monotonic()
    if msg.status != 200:
        stats.send_errors[phase] += 1
        msg.expected = 0
