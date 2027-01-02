"""A stored bridge on a platform this server no longer offers (its feature
flag turned off) is still listed, so a workspace admin can see why it stopped
and delete it, rather than the whole listing failing on it. An edit to its
settings is refused with the same reason."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import CollaborationBridge
from switch_core.feature_flags import ZULIP_MESSAGING
from switch_core.gateway.collaborations import list_bridges, update_bridge
from switch_core.gateway.schemas import BridgeUpdateRequest
from tests.switch_core.gateway.test_collaborations_authz import (
    _BRIDGE_STORE,
    _ROOM_STORE,
    _admin,
    _make_bridge,
    _NoRunningBridges,
)
from tests.switch_core.telemetry.test_bridge_connect_reporting import (
    _service_with_telemetry,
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


async def test_an_edit_to_its_settings_is_refused_with_why(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Against the lifecycle service itself, which knows no adapter for the
    platform: the edit is refused as not offered, not failed as an unknown
    type, and nothing is stored."""
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge_id)
            .values(type="zulip")
        )
        await session.commit()
    service, _ = _service_with_telemetry(session_factory)
    service.register_unoffered("zulip", "Zulip", frozenset({ZULIP_MESSAGING}))

    try:
        async with session_factory() as session:
            with pytest.raises(HTTPException) as refused:
                await update_bridge(
                    bridge_id,
                    BridgeUpdateRequest(
                        connection_config={"server_url": "https://zulip.example.org"}
                    ),
                    session,
                    _BRIDGE_STORE,
                    _ROOM_STORE,
                    service,
                    _admin(),
                )
    finally:
        await service._telemetry.aclose()  # type: ignore[union-attr]

    assert refused.value.status_code == 422
    assert "no longer offers Zulip" in refused.value.detail
    async with session_factory() as session:
        bridge = await _BRIDGE_STORE.get(session, bridge_id)
    assert bridge is not None
    assert "server_url" not in (bridge.connection_config or {})
