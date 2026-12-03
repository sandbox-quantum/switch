"""Smoke test for the benchmark harness itself.

No measurement is asserted here — only that the machinery the measurements
rest on works, without the Node side: the real agent-bridge app serves on a
real socket, a controller connects and an agent is placed on it, an addressed
message is delivered on the controller's stream, and the session's reply and
turn row come back through the routes a session host uses, acting for the
agent with the controller's token. Every server-side point fires and
correlates to the same message.

The `reply_committed` assertion is the load-bearing one. It is recorded by a
SQLAlchemy engine listener that reads a context variable set by the ASGI
wrapper several layers up, through the greenlet SQLAlchemy uses to bridge sync
and async. If that propagation ever stops holding, every figure involving the
commit point silently loses its population, and this is where it is caught.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import httpx
import pytest

from tests.benchmarks.client import ControllerConnection
from tests.benchmarks.server import BenchServer
from tests.benchmarks.trace import (
    REPLY_ACCEPTED,
    REPLY_COMMITTED,
    REPLY_RECEIVED,
    SSE_PUSH,
    TURN_REPORTED,
    TraceCollector,
    correlation_for,
    measure,
)

pytestmark = [pytest.mark.benchmark, pytest.mark.asyncio(loop_scope="session")]


async def test_harness_serves_and_instruments_one_message(
    bench: BenchServer, collector: TraceCollector
) -> None:
    controller = await bench.enroll_controller("bench-machine")
    connection = ControllerConnection(
        base_url=bench.base_url,
        controller_id=controller.controller_id,
        access_token=controller.access_token,
    )
    await connection.open(timeout=15.0)
    try:
        target = await bench.place_agent(controller, "bench-target")
        # It posts in-process, so it needs no controller.
        poster = await bench.register_agent("bench-poster")
        await bench.start_clients(timeout=30.0)

        room_id = await bench.create_room(
            "bench-smoke-room", [target.agent_id, poster.agent_id]
        )
        session_id = str(uuid.uuid4())
        attached = await connection.next_frame("agent.attached", timeout=10.0)
        assert attached.data["agent_id"] == target.agent_id

        posted = await bench.address(
            sender=poster,
            room_id=room_id,
            target=target.name,
            body=f"@{target.name} baseline benchmark harness check",
        )

        event = await connection.next_agent_event(
            target.agent_id, "message", timeout=20.0
        )
        message_id = event["payload"]["message_id"]
        correlation = correlation_for(event["room_id"], message_id)
        # The driver has no stream of its own — the controller holds it — so
        # it names the message it posted from what `address` returned.
        assert posted == message_id
        # The controller routes by its own map; Switch does not say which
        # session an event is for.
        assert "session_id" not in event

        # The controller acts for its agent: its own token, the agent named.
        acting = {**controller.headers, "X-Switch-Agent-Id": target.agent_id}
        async with httpx.AsyncClient(base_url=bench.base_url, timeout=30.0) as client:
            turn = await client.post(
                f"/agent-sessions/{session_id}/activity",
                json={
                    "turn_id": "turn-1",
                    "item_id": "turn",
                    "kind": "turn",
                    "revision": 1,
                    "status": "completed",
                    "title": "Answered",
                    "text": "",
                    "command_id": None,
                    "room_id": room_id,
                    "thread_id": message_id,
                    "message_id": message_id,
                    "occurred_at": datetime.now(UTC).isoformat(),
                },
                headers=acting,
            )
            assert turn.status_code == 200, turn.text

            reply = await client.post(
                f"/agents/{target.agent_id}/ops/post_message",
                json={
                    "body": f"switch-bench-reply:smoke room={room_id} "
                    f"message={message_id}"
                },
                headers={
                    **acting,
                    "X-Switch-Room-Id": room_id,
                    "X-Switch-Session-Id": session_id,
                },
            )
            assert reply.status_code == 200, reply.text
    finally:
        await connection.close()

    # Posted in the room the controller named.
    assert (await bench.replies())[correlation] == [room_id]
    rows = await bench.activity_rows(target.agent_id)
    assert [(row.session_id, row.kind, row.message_id) for row in rows] == [
        (session_id, "turn", message_id)
    ]

    points = collector.by_correlation()
    assert correlation in points, (
        f"nothing was traced for {correlation}; traced: {sorted(points)}"
    )
    recorded = points[correlation]
    for point in (
        SSE_PUSH,
        TURN_REPORTED,
        REPLY_RECEIVED,
        REPLY_COMMITTED,
        REPLY_ACCEPTED,
    ):
        assert point in recorded, (
            f"{point} was never recorded for {correlation}; got {sorted(recorded)}"
        )

    report, missing = measure(
        collector,
        start_point=SSE_PUSH,
        end_point=REPLY_RECEIVED,
        name="push → reply received",
    )
    assert missing == []
    assert report.samples == 1
    assert not report.cross_process
    assert report.p50 >= 0
