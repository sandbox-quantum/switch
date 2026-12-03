"""BearerAuthMiddleware binds the tenant of the resolved credential (CHOO-2623)
before the wrapped app ever runs — and unbinds it once that call returns, so
it cannot outlive the request. The credential here is an OIDC token, mapped to
its agent through `Agent.oauth_client_id`; a controller acting as an agent is
covered in `management/test_act_as.py`.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.auth import BearerAuthMiddleware
from switch_core.db.models import Agent, Client, Tenant, User
from switch_core.db.stores.agent_store import AgentStore
from switch_core.tenant_context import current_tenant_id
from tests.switch_core.management.harness import OIDCByClientId

TENANT_A = "bearer-auth-tenant-a"


async def seed_oidc_agent(
    session_factory: async_sessionmaker[AsyncSession],
    oauth_client_id: str,
    tenant_id: str,
) -> str:
    """A workspace with one agent, reached by an OIDC token for
    `oauth_client_id`. Returns the agent's id."""
    async with session_factory() as session:
        session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        await session.flush()

        user = User(
            name="owner", email=f"owner-{tenant_id}@example.invalid", role="user"
        )
        session.add(user)
        await session.flush()

        client = Client(
            tenant_id=tenant_id,
            transport_user_id=f"@bearer-agent-{tenant_id}:test",
            display_name="bearer-agent",
            type="agent",
        )
        session.add(client)
        await session.flush()

        agent = Agent(
            tenant_id=tenant_id,
            name=f"bearer-agent-{tenant_id}",
            description="desc",
            agent_type="always_on",
            connector_type="claude_code",
            integration_profile={"connection_model": "always_on"},
            client_id=client.id,
            owner_id=user.id,
            oauth_client_id=oauth_client_id,
        )
        session.add(agent)
        await session.commit()
        return agent.id


def _middleware(session_factory: Any) -> tuple[BearerAuthMiddleware, dict]:
    captured: dict[str, Any] = {}

    async def _app(scope: Any, receive: Any, send: Any) -> None:
        # Read while the middleware's `self.app(...)` call is still on the
        # stack — the only place the bound tenant is supposed to be visible.
        captured["tenant_id"] = current_tenant_id()
        captured["agent_id"] = scope.get("agent_id")

    mw = BearerAuthMiddleware(
        _app,
        agent_store=AgentStore(),
        session_factory=session_factory,
        oidc_validator=OIDCByClientId(),  # type: ignore[arg-type]
    )
    return mw, captured


async def _dispatch(
    mw: BearerAuthMiddleware, token: str, path: str = "/agents/whatever"
) -> list[dict]:
    async def receive() -> dict:
        return {"type": "http.request"}

    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "path": path,
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    }
    await mw(scope, receive, send)
    return sent


class TestBearerAuthBindsTheAgentsTenant:
    async def test_the_agents_tenant_is_bound_during_the_call(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        agent_id = await seed_oidc_agent(session_factory, "oc-a", TENANT_A)
        mw, captured = _middleware(session_factory)

        sent = await _dispatch(mw, "oc-a")

        assert sent == []  # never rejected — the inner app ran
        assert captured["agent_id"] == agent_id
        assert captured["tenant_id"] == TENANT_A

    @pytest.mark.no_ambient_tenant
    async def test_the_tenant_is_not_bound_before_or_after_the_call(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await seed_oidc_agent(session_factory, "oc-a", TENANT_A)
        mw, _ = _middleware(session_factory)

        assert current_tenant_id() is None
        await _dispatch(mw, "oc-a")
        assert current_tenant_id() is None

    @pytest.mark.no_ambient_tenant
    async def test_an_unknown_token_binds_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        mw, captured = _middleware(session_factory)

        sent = await _dispatch(mw, "not-a-real-client")

        assert sent[0]["status"] == 401
        assert captured == {}
        assert current_tenant_id() is None
