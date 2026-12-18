"""The line a session host posts in an agent's name for a turn that ended
without the agent posting: sent as written, but marked as said for the agent
and not metered, so it is neither a message the agent sent nor one the
workspace pays for."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.agent_core import AgentCore, is_host_no_reply
from switch_core.clients.admin_messages import SAID_FOR_AGENT_FLAG
from switch_core.tenant_context import tenant_scope
from switch_core.trust.client import TrustCheckResult


@pytest.fixture(autouse=True)
def _bound_workspace() -> Iterator[None]:
    with tenant_scope("tenant-a"):
        yield


class _Passes:
    async def check(
        self,
        *,
        tenant_id: str,
        role: str,
        content: str,
        room_id: str,
        agent: object = None,
    ) -> TrustCheckResult:
        return TrustCheckResult("ok", "p", "policy")


class _Client:
    def __init__(self) -> None:
        self.sends: list[dict[str, Any]] = []
        self.agent = SimpleNamespace(id="agent-1", name="helper", display_name=None)

    def admit_message(self, authored: str | None, room_id: str) -> None:
        return None

    async def send_message(self, room_id: str, content: str, **kw: Any) -> str:
        self.sends.append({"body": content, **kw})
        return f"$event-{len(self.sends)}"


def _core(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[AgentCore, _Client]:
    client = _Client()

    async def _room(agent_id: str, room_id: str) -> SimpleNamespace:
        return SimpleNamespace(id=room_id, transport_room_id="!room", bridge_id=None)

    async def _typing(*_args: object) -> None:
        return None

    core = object.__new__(AgentCore)
    core.session_factory = session_factory  # type: ignore[assignment]
    core.require_room_poster = _room  # type: ignore[assignment]
    core.client_lifecycle = SimpleNamespace(  # type: ignore[assignment]
        get_by_agent_id=lambda agent_id: client,
        get_tenant_agent=lambda agent_id, tenant_id: client,
    )
    core.trust_client = _Passes()  # type: ignore[assignment]
    core._set_typing = _typing  # type: ignore[method-assign]
    return core, client


async def test_the_hosts_line_is_said_for_the_agent_and_not_metered(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    core, client = _core(session_factory)
    await core.send_message("agent-1", "room-1", "I finished without replying.")

    [sent] = client.sends
    assert sent["body"] == "I finished without replying."
    assert sent["metered"] is False
    assert sent["extra_content"] == {SAID_FOR_AGENT_FLAG: True}


@pytest.mark.parametrize(
    "body",
    [
        "Done: I finished without replying to the old thread.",
        "I finished without replying. Anything else?",
        "I finished the refactor.",
        # The failed turn's line goes on in free text, which an agent could
        # write itself to post for free: it stays the agent's message.
        "I finished without replying. The turn failed: 529 overloaded.",
        "I finished without replying. The turn failed: " + "free text " * 50,
    ],
)
async def test_the_agents_own_words_are_its_message(
    session_factory: async_sessionmaker[AsyncSession], body: str
) -> None:
    core, client = _core(session_factory)
    await core.send_message("agent-1", "room-1", body)

    [sent] = client.sends
    assert sent["metered"] is True
    assert sent["extra_content"] is None
    assert not is_host_no_reply(body)
