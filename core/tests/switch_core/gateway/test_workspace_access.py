"""Revoking a person's access in a workspace while their agents stay.

Every key of theirs goes (the credentials of the machines they enrolled); the
agents they own are left in place, since no key stands behind an agent.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Agent, ApiKey
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.gateway.workspace_access import revoke_workspace_access
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.management.harness import TEST_KEYRING, add_member


async def _nothing(*_args: Any) -> list[Any]:
    return []


async def test_every_key_goes_and_the_agents_stay(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await add_member(session_factory, "leaving")
    async with session_factory() as session:
        agent = await add_agent(session, name="working", owner_id=owner.id)
        for key_type in ("controller", "controller_enrollment"):
            session.add(
                ApiKey(
                    user_id=owner.id,
                    key_hash=f"{key_type}-hash",
                    encrypted_key=TEST_KEYRING.encrypt("secret"),
                    label=key_type,
                    type=key_type,
                )
            )
        await session.commit()

    async with session_factory() as session:
        revoked = await revoke_workspace_access(
            session,
            owner.id,
            api_key_store=ApiKeyStore(),
            broker=SimpleNamespace(remove_connections=_nothing),  # type: ignore[arg-type]
            sign_in_flows=SimpleNamespace(discard_for_user=_nothing),  # type: ignore[arg-type]
        )
        await session.commit()

    async with session_factory() as session:
        left = list(
            await session.scalars(select(ApiKey.id).where(ApiKey.user_id == owner.id))
        )
        kept = await session.get(Agent, agent.id)
    assert left == []
    assert revoked.keys_deleted == 2
    assert kept is not None
    assert kept.owner_id == owner.id
