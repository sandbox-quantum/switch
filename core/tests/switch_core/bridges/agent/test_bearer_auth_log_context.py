"""BearerAuthMiddleware's log-context restore on the agent-authenticated path,
a controller acting as one of its agents.

Mirrors `test_logging_context.py`'s finalisation case for the raw
`bind_log_context`/`unbind_log_context` pair the middleware used to carry in a
`try`/`finally`: a downstream app coroutine dropped while suspended and
finalised by the garbage collector runs its `finally` in whatever context the
collector happens to be in, not the one the token was bound in.

The controller and its agent are resolved by a fake authenticator, from
memory rather than a database lookup, so the only suspension point left in the
middleware's coroutine is the downstream app — the one this test needs to
control.
"""

from __future__ import annotations

import contextvars
from collections.abc import Coroutine, Generator
from types import SimpleNamespace
from typing import Any

from switch_core.bridges.agent.auth import BearerAuthMiddleware, ControllerPrincipal
from switch_core.db.models import Agent
from switch_core.db.stores.agent_store import AgentStore
from switch_core.logging_context import current_log_context, log_context

TOKEN = "controller-token"
AGENT_ID = "agent-1"
CONTROLLER_ID = "controller-1"
TENANT_ID = "tenant-1"


class _Suspend:
    """An await that suspends once, so a coroutine can be left mid-scope with
    no event loop in sight."""

    def __await__(self) -> Generator[None, None, None]:
        yield


def _drive_then_finalise_elsewhere(coro: Coroutine[Any, Any, None]) -> None:
    """Enter the scope inside its own context, then close from this one —
    what the garbage collector does to a coroutine dropped while suspended."""
    contextvars.copy_context().run(coro.send, None)
    coro.close()


class _InMemoryController:
    """A controller authenticator that knows one controller, bound to one
    agent, and answers every question without awaiting anything."""

    def __init__(self, agent: Agent) -> None:
        self._agent = agent
        self.presence = SimpleNamespace(
            binding=lambda agent_id: (
                SimpleNamespace(controller_id=CONTROLLER_ID, tenant_id=TENANT_ID)
                if agent_id == AGENT_ID
                else None
            )
        )
        self.auth_cache = SimpleNamespace(
            agent=lambda tenant_id, agent_id: (
                self._agent if agent_id == AGENT_ID else None
            )
        )

    def handles(self, path: str) -> bool:
        return False

    def is_controller_token(self, token: str) -> bool:
        return token == TOKEN

    async def authenticate(self, token: str, path: str) -> ControllerPrincipal:
        return ControllerPrincipal(
            controller_id=CONTROLLER_ID,
            owner_id="user-1",
            tenant_id=TENANT_ID,
            key_id=None,
        )

    async def stopped_by_archive(self, binding: object) -> bool:
        return False


def _middleware() -> tuple[BearerAuthMiddleware, dict]:
    called: dict[str, Any] = {}

    async def _app(scope: Any, receive: Any, send: Any) -> None:
        called["scope"] = scope
        await _Suspend()

    agent = Agent(
        id=AGENT_ID,
        tenant_id=TENANT_ID,
        name="agent",
        description="",
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={},
        client_id="client-1",
    )

    async def _never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an in-memory agent should make a DB lookup unnecessary")

    mw = BearerAuthMiddleware(
        _app,
        agent_store=AgentStore(),
        session_factory=_never,  # type: ignore[arg-type]
        controller_auth=_InMemoryController(agent),  # type: ignore[arg-type]
    )
    return mw, called


async def test_the_agent_log_context_survives_being_closed_from_another_context() -> (
    None
):
    mw, called = _middleware()

    async def receive() -> dict:
        return {"type": "http.request"}

    async def send(message: dict) -> None:
        return None

    scope = {
        "type": "http",
        "path": f"/agents/{AGENT_ID}/rooms",
        "headers": [(b"authorization", f"Bearer {TOKEN}".encode())],
    }

    with log_context(request_id="caller"):
        _drive_then_finalise_elsewhere(mw(scope, receive, send))
        assert called["scope"]["agent_id"] == AGENT_ID, (
            "middleware never reached the app"
        )
        assert current_log_context().request_id == "caller", (
            "finalising a dropped downstream coroutine leaked the agent's log "
            "context into the collector's context"
        )
