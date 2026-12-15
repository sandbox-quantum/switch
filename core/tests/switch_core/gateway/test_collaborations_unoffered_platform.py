"""A stored bridge on a platform this server no longer offers (its feature
flag turned off) is still listed, so a workspace admin can see why it stopped
and delete it, rather than the whole listing failing on it."""

from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import CollaborationBridge
from switch_core.gateway.collaborations import list_bridges
from tests.switch_core.gateway.test_collaborations_authz import (
    _BRIDGE_STORE,
    _ROOM_STORE,
    _admin,
    _make_bridge,
    _NoRunningBridges,
)


class _ZulipNotOffered(_NoRunningBridges):
    def typed_commands(self, bridge_type, connection_config):
        raise AssertionError("no commands are asked of a platform not offered")

    def unoffered_platform(self, bridge_type: str) -> str | None:
        return "Zulip" if bridge_type == "zulip" else None


async def test_it_is_listed_with_why_it_stopped_and_no_commands(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge_id)
            .values(type="zulip")
        )
        await session.commit()

    async with session_factory() as session:
        listed = await list_bridges(
            session,
            _BRIDGE_STORE,
            _ROOM_STORE,
            _ZulipNotOffered(),  # type: ignore[arg-type]
            _admin(),
            True,
        )

    [detail] = [d for d in listed if d.bridge_id == bridge_id]
    assert detail.attention is not None
    assert "no longer offers Zulip" in detail.attention
    assert detail.commands == {}
    assert detail.can_delete
