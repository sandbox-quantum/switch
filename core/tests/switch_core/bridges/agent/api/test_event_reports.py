"""An agent's report of its tool and model calls: how much one report may
carry and how often reports may come, each refused before a row is written."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from switch_core.bridges.agent.api import handlers
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.config import SwitchConfig
from switch_core.db.models import TENANT_ZERO_ID
from switch_core.delivery.send_limits import SendLimits
from switch_core.tenant_context import tenant_scope

AGENT_ID = "agent-1"
ROOM_ID = "room-1"
TRANSPORT_ROOM_ID = "!room-1:test"


class _Client:
    """The agent's actor: draws on a real allowance and records each row."""

    def __init__(self, limits: SendLimits) -> None:
        self.limits = limits
        self.transport = object()
        self.rows: list[tuple[str, str, dict[str, Any]]] = []

    def admit_message(self, authored: str | None, room_id: str) -> None:
        self.limits.admit(AGENT_ID, authored, actor="agent")

    async def send_event(
        self, room_id: str, event_type: str, content: dict[str, Any]
    ) -> None:
        self.rows.append((room_id, event_type, content))


def _core(*, burst: int = 30, **settings: object) -> tuple[AgentCore, _Client]:
    client = _Client(
        SendLimits(
            max_message_chars=64 * 1024, burst=burst, per_second=0.001, clock=lambda: 0
        )
    )
    core = object.__new__(AgentCore)
    core.config = SwitchConfig.model_construct(**settings)

    async def member(agent_id: str, room_id: str) -> SimpleNamespace:
        return SimpleNamespace(transport_room_id=TRANSPORT_ROOM_ID)

    core.require_room_member = member  # type: ignore[method-assign]
    core.client_lifecycle = SimpleNamespace(  # type: ignore[assignment]
        get_by_agent_id=lambda agent_id: client,
        get_tenant_agent=lambda agent_id, tenant_id: client,
    )
    return core, client


def _tool_call(n: int, **overrides: Any) -> dict[str, Any]:
    return {
        "type": "tool_call",
        "tool_name": "Bash",
        "arguments": {"command": f"ls {n}"},
        "result": "ok",
        "request_id": f"r{n}",
        "timestamp": "2026-11-30T12:00:00Z",
        **overrides,
    }


def _llm_call(n: int) -> dict[str, Any]:
    return {
        "type": "llm_call",
        "model": "a-model",
        "messages": [{"role": "user", "content": "hi"}],
        "response": {"text": "hello"},
        "request_id": f"m{n}",
        "timestamp": "2026-11-30T12:00:01Z",
    }


async def _report(core: AgentCore, events: list[dict[str, Any]]) -> Response:
    app = FastAPI()
    app.include_router(handlers.router, prefix="/agents")
    app.dependency_overrides[handlers.get_agent_from_scope] = lambda: SimpleNamespace(
        id=AGENT_ID
    )
    app.dependency_overrides[handlers.get_protocol] = lambda: core
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        # The agent's client is looked up within the bound workspace.
        with tenant_scope(TENANT_ZERO_ID):
            return await http.post(
                f"/agents/{AGENT_ID}/events/report",
                json={"room_id": ROOM_ID, "events": events},
            )


async def test_a_report_writes_one_row_per_event() -> None:
    core, client = _core()

    response = await _report(core, [_tool_call(0), _llm_call(1)])

    assert response.status_code == 202
    assert [(room, kind) for room, kind, _ in client.rows] == [
        (TRANSPORT_ROOM_ID, "com.switch.report.tool_call"),
        (TRANSPORT_ROOM_ID, "com.switch.report.llm_call"),
    ]
    assert client.rows[0][2] == {
        "agent_id": AGENT_ID,
        "tool_id": "Bash",
        "args": {"command": "ls 0"},
        "result": "ok",
        "room_seq": 0,
    }


async def test_more_events_than_one_report_carries_are_refused_and_none_written() -> (
    None
):
    core, client = _core(agent_report_max_events=3)

    response = await _report(core, [_tool_call(n) for n in range(4)])

    assert response.status_code == 422
    assert response.json()["detail"] == (
        "This report carries 4 events, and Switch takes at most 3 in one report. "
        "Send them in several."
    )
    assert client.rows == []


async def test_an_event_larger_than_one_may_be_is_refused_and_none_written() -> None:
    core, client = _core(agent_report_max_event_bytes=1024)

    response = await _report(
        core, [_tool_call(0), _tool_call(1, result="x" * 2000), _tool_call(2)]
    )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail.startswith("Event 1 of this report is ")
    assert "Switch stores at most 1,024 for one event" in detail
    assert client.rows == []


async def test_reports_past_the_agents_allowance_are_refused_and_none_written() -> None:
    """One report draws one from the agent's message allowance, whatever it
    carries."""
    core, client = _core(burst=2)

    answers = [
        (await _report(core, [_tool_call(n), _tool_call(n + 10)])).status_code
        for n in range(3)
    ]

    assert answers == [202, 202, 429]
    assert len(client.rows) == 4


async def test_a_refused_report_spends_none_of_the_allowance() -> None:
    core, client = _core(burst=1, agent_report_max_events=1)

    refused = await _report(core, [_tool_call(0), _tool_call(1)])
    accepted = await _report(core, [_tool_call(2)])

    assert (refused.status_code, accepted.status_code) == (422, 202)
    assert len(client.rows) == 1


def test_the_defaults_take_an_ordinary_report() -> None:
    config = SwitchConfig.model_construct()
    assert config.agent_report_max_events == 50
    assert config.agent_report_max_event_bytes == 64 * 1024
