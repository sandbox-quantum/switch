"""A credential of an archived workspace is refused at the bearer middleware
with a 403 its client can tell apart from a bad credential. Nothing is
revoked, so Restore lets the same credential in again. The credential here is
an OIDC token; a controller acting for an agent of an archived workspace is
covered in `management/`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.archived_workspace import WORKSPACE_ARCHIVED
from switch_core.bridges.agent.auth import BearerAuthMiddleware
from switch_core.db.models import Tenant
from switch_core.db.stores.agent_store import AgentStore
from tests.switch_core.bridges.agent.test_bearer_auth_tenant_binding import (
    seed_oidc_agent,
)
from tests.switch_core.management.harness import OIDCByClientId

TENANT = "archived-workspace-tenant"


async def _archive(
    session_factory: async_sessionmaker[AsyncSession], *, archived: bool
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(Tenant)
            .where(Tenant.id == TENANT)
            .values(archived_at=datetime.now(UTC) if archived else None)
        )
        await session.commit()


def _middleware(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[BearerAuthMiddleware, list[str]]:
    reached: list[str] = []

    async def _app(scope: Any, receive: Any, send: Any) -> None:
        reached.append(scope["path"])

    return (
        BearerAuthMiddleware(
            _app,
            agent_store=AgentStore(),
            session_factory=session_factory,
            oidc_validator=OIDCByClientId(),  # type: ignore[arg-type]
        ),
        reached,
    )


async def _dispatch(
    mw: BearerAuthMiddleware, token: str, path: str = "/agents/whatever"
) -> list[dict]:
    async def receive() -> dict:
        return {"type": "http.request"}

    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    await mw(
        {
            "type": "http",
            "path": path,
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        },
        receive,
        send,
    )
    return sent


def _refusal(sent: list[dict]) -> tuple[int, dict[str, Any]]:
    return sent[0]["status"], json.loads(sent[1]["body"])


_ARCHIVED = {
    "error": {
        "code": "workspace_archived",
        "message": WORKSPACE_ARCHIVED,
        "retryable": False,
    }
}


async def test_an_oidc_client_of_an_archived_workspace_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await seed_oidc_agent(session_factory, "oc", TENANT)
    mw, reached = _middleware(session_factory)
    assert await _dispatch(mw, "oc") == []
    assert reached == ["/agents/whatever"]

    await _archive(session_factory, archived=True)
    sent = await _dispatch(mw, "oc")

    assert reached == ["/agents/whatever"]
    assert _refusal(sent) == (403, _ARCHIVED)


async def test_restoring_the_workspace_lets_the_same_credential_in_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await seed_oidc_agent(session_factory, "oc", TENANT)
    await _archive(session_factory, archived=True)
    mw, reached = _middleware(session_factory)
    assert _refusal(await _dispatch(mw, "oc"))[0] == 403

    await _archive(session_factory, archived=False)

    assert await _dispatch(mw, "oc") == []
    assert reached == ["/agents/whatever"]
