"""A stored bridge on a platform this build ships but this deployment does not
offer is refused with the flag that would run it, once, rather than as an
unknown type with a stack trace on every hand-over."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.models import BridgeStartRefused
from switch_core.db.models import CollaborationBridge
from switch_core.feature_flags import ADDITIONAL_MESSAGING_PLATFORMS, ZULIP_MESSAGING
from tests.switch_core.bridges.collaboration.test_lifecycle_tenant_binding import (
    _make_bridge,
    _make_tenant,
    _StubAdapter,
    _StubConfig,
)
from tests.switch_core.telemetry.test_bridge_connect_reporting import (
    _service_with_telemetry,
)


async def test_it_is_refused_naming_the_flags_and_not_tried_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, tenant)
        bridge_id, _ = await _make_bridge(session, tenant_id=tenant)
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge_id)
            .values(type="zulip")
        )
        await session.commit()

    service, _ = _service_with_telemetry(session_factory)
    service.register_unoffered(
        "zulip", "Zulip", frozenset({ZULIP_MESSAGING, ADDITIONAL_MESSAGING_PLATFORMS})
    )

    with pytest.raises(BridgeStartRefused) as refused:
        await service.start(bridge_id)
    assert "on Zulip, which this server does not offer" in str(refused.value)
    assert "additional_messaging_platforms or zulip_messaging feature flag" in str(
        refused.value
    )
    assert service.unoffered_platform("zulip") == "Zulip"

    with pytest.raises(BridgeStartRefused, match="refused here before"):
        await service.start(bridge_id)
    await service._telemetry.aclose()  # type: ignore[union-attr]


def test_a_registered_platform_is_never_unoffered(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    service, _ = _service_with_telemetry(session_factory)
    service.register_unoffered("zulip", "Zulip", frozenset({ZULIP_MESSAGING}))

    service.register_adapter("zulip", _StubAdapter, _StubConfig)

    assert service.unoffered_platform("zulip") is None
    with pytest.raises(ValueError, match="is registered"):
        service.register_unoffered("zulip", "Zulip", frozenset({ZULIP_MESSAGING}))
