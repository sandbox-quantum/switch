"""Which bridge a command for a channel this one does not run belongs to.

Slack does not namespace slash commands: where several Switch apps in one
Slack workspace register the same command, Slack hands it to the app installed
last, whichever app is in the channel. The bridge whose app it reached asks
`PlatformAdapter.other_bridge_for_channel` for the bridge that runs the
channel, and hands the command over. These pin who that may be: a bridge of
the same tenant and platform with a room for the channel, never one in another
tenant, and nobody when the asking bridge has a room for it itself.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.db.models import Client, CollaborationBridge, Room

from .test_lifecycle_tenant_binding import (
    _make_tenant,
    _service,
    _StubAdapter,
    _StubConfig,
)


class _Adapter(_StubAdapter):
    def __init__(self, *, config: Any) -> None:
        PlatformAdapter.__init__(self)
        super().__init__(config=config)


async def _bridge(
    session: AsyncSession,
    *,
    tenant_id: str,
    bridge_type: str,
    channels: tuple[str, ...],
) -> str:
    """A bridge in `tenant_id` with a room on each of `channels`."""
    client = Client(
        tenant_id=tenant_id,
        transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
        display_name="bridge client",
        type="bridge",
    )
    session.add(client)
    await session.flush()
    bridge = CollaborationBridge(
        tenant_id=tenant_id,
        type=bridge_type,
        display_name=f"{bridge_type} {uuid.uuid4().hex[:4]}",
        client_id=client.id,
        status="active",
    )
    session.add(bridge)
    await session.flush()
    for channel_id in channels:
        session.add(
            Room(
                tenant_id=tenant_id,
                transport_room_id=f"!room-{uuid.uuid4().hex[:8]}:test",
                name=f"room on {channel_id}",
                description="",
                bridge_id=bridge.id,
                external_channel_id=channel_id,
            )
        )
    await session.flush()
    return bridge.id


async def test_a_channel_is_found_only_on_a_same_tenant_same_platform_bridge(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    elsewhere = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, tenant)
        await _make_tenant(session, elsewhere)
        picked = await _bridge(
            session, tenant_id=tenant, bridge_type="slack", channels=("C-own",)
        )
        runner = await _bridge(
            session,
            tenant_id=tenant,
            bridge_type="slack",
            channels=("C-shared", "C-own"),
        )
        second_runner = await _bridge(
            session, tenant_id=tenant, bridge_type="slack", channels=("C-shared",)
        )
        other_tenant = await _bridge(
            session, tenant_id=elsewhere, bridge_type="slack", channels=("C-foreign",)
        )
        other_platform = await _bridge(
            session, tenant_id=tenant, bridge_type="mattermost", channels=("C-mm",)
        )
        await session.commit()

    service = _service(session_factory)
    service.register_adapter("slack", _Adapter, _StubConfig)
    service.register_adapter("mattermost", _Adapter, _StubConfig)

    async def _run(
        bridge_id: str, tenant_id: str, core: CollaborationCore, *_: object
    ) -> None:
        # What the real run does before it counts a bridge as serving: the
        # core maps its rooms as it starts.
        await core.reload_channel_map()
        service._connected.add(bridge_id)
        await asyncio.Event().wait()

    service._run_bridge = _run  # type: ignore[method-assign]

    try:
        every = (picked, runner, second_runner, other_tenant, other_platform)
        for bridge_id in every:
            await service.start(bridge_id)
        for _ in range(100):
            if len(service._connected) == len(every):
                break
            await asyncio.sleep(0.01)
        assert len(service._connected) == len(every)

        adapters = {
            bridge_id: service._bridges[bridge_id].adapter for bridge_id in every
        }
        lookup = adapters[picked].other_bridge_for_channel
        first, second = sorted((runner, second_runner))

        # What the bridge itself is given: the same tenant's bridges on its
        # platform, in the same order each time.
        assert service._bridges[picked]._other_bridges() == [
            service._bridges[first],
            service._bridges[second],
        ]
        # Of two with a room for the channel, the same one every time.
        assert lookup("C-shared") is adapters[first]
        assert lookup("C-shared") is adapters[first]
        # It has a room for that channel itself.
        assert lookup("C-own") is None
        assert adapters[first].other_bridge_for_channel("C-shared") is None
        # Nothing here runs it.
        assert lookup("C-unknown") is None
        # Never another tenant's bridge, nor another platform's.
        assert lookup("C-foreign") is None
        assert lookup("C-mm") is None

        # A bridge that stopped serving is not handed anything.
        await service.stop(first)
        assert lookup("C-shared") is adapters[second]
        await service.stop(second)
        assert lookup("C-shared") is None
    finally:
        await service.stop_all()
