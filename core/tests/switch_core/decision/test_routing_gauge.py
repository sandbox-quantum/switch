"""`switch.rooms.routing`: every workspace's rooms counted by routing mode and
where it comes from, sampled through the restricted role as a deployment runs
it, and how one room's metadata reads."""

from __future__ import annotations

import time
import uuid
from collections import Counter

import pytest
from sqlalchemy import func

from switch_core.db.models import TENANT_ZERO_ID, Room, Tenant
from switch_core.decision.routing import RoutingMode
from switch_core.decision.routing_gauge import (
    RoomRoutingGauge,
    _RoomKeys,
    _Sample,
    room_routing,
)
from switch_core.observability.catalogue import ROOMS_ROUTING
from switch_core.tenant_context import tenant_scope
from tests.conftest import RLSHarness

pytestmark = pytest.mark.no_ambient_tenant


def _keys(
    mode: str | None = None,
    assigned: bool = False,
    auto_route_on: str | None = None,
    follow_ups_off: str | None = None,
) -> _RoomKeys:
    return _RoomKeys(
        mode=mode,
        assigned=assigned,
        auto_route_on=auto_route_on,
        follow_ups_off=follow_ups_off,
    )


@pytest.mark.parametrize(
    ("keys", "workspace_default", "expected"),
    [
        (
            _keys(mode="mentions_only"),
            RoutingMode.AUTO_ROUTE,
            ("mentions_only", "own"),
        ),
        (_keys(mode="one_agent", assigned=True), None, ("one_agent", "own")),
        # Before the routing migration: the old keys, read as it maps them.
        (_keys(assigned=True, auto_route_on="true"), None, ("one_agent", "own")),
        (_keys(auto_route_on="true"), None, ("auto_route", "own")),
        (_keys(auto_route_on="false"), None, ("follow_ups", "own")),
        (
            _keys(auto_route_on="false", follow_ups_off="true"),
            None,
            ("mentions_only", "own"),
        ),
        (
            _keys(),
            RoutingMode.MENTIONS_ONLY,
            ("mentions_only", "workspace_default"),
        ),
        (_keys(), None, ("auto_route", "server_default")),
        (_keys(mode="from_the_future"), None, ("auto_route", "server_default")),
    ],
)
def test_a_rooms_routing(
    keys: _RoomKeys,
    workspace_default: RoutingMode | None,
    expected: tuple[str, str],
) -> None:
    assert (
        room_routing(
            keys,
            workspace_default=workspace_default,
            server_default=RoutingMode.AUTO_ROUTE,
        )
        == expected
    )


async def test_every_workspaces_rooms_are_counted(rls_harness: RLSHarness) -> None:
    other = f"tenant-{uuid.uuid4().hex[:8]}"
    rooms = [
        (
            TENANT_ZERO_ID,
            {"routing": {"mode": "mentions_only", "agent_id": None}},
            None,
        ),
        (TENANT_ZERO_ID, {"auto_route_on": False}, None),
        (TENANT_ZERO_ID, None, None),
        (other, None, None),
        (other, {"routing": {"mode": "one_agent", "agent_id": "a-1"}}, None),
        # Neither counts: an archived room, and a direct message.
        (TENANT_ZERO_ID, {"routing": {"mode": "one_agent"}}, "archived"),
        (TENANT_ZERO_ID, None, "direct"),
    ]
    with tenant_scope(other):
        async with rls_harness.owner() as session:
            session.add(Tenant(id=other, slug=other, name="Other"))
            await session.commit()
    for tenant_id, metadata, kind in rooms:
        with tenant_scope(tenant_id):
            async with rls_harness.owner() as session:
                session.add(
                    Room(
                        tenant_id=tenant_id,
                        transport_room_id=f"!{uuid.uuid4().hex}:test",
                        name="room",
                        description="",
                        metadata_=metadata,
                        channel_type="direct" if kind == "direct" else None,
                        archived_at=func.now() if kind == "archived" else None,
                    )
                )
                await session.commit()

    async def workspace_default(_session: object, tenant_id: str) -> RoutingMode | None:
        return RoutingMode.FOLLOW_UPS if tenant_id == other else None

    gauge = RoomRoutingGauge(
        server_default=RoutingMode.AUTO_ROUTE,
        workspace_default=workspace_default,  # type: ignore[arg-type]
        sample_seconds=60,
        clock=time.monotonic,
    )
    await gauge.sample(rls_harness.restricted)

    readings = {
        (r.attributes["mode"], r.attributes["source"]): r.value
        for r in gauge.readings()
    }
    assert all(r.spec is ROOMS_ROUTING for r in gauge.readings())
    assert {key: value for key, value in readings.items() if value} == {
        ("mentions_only", "own"): 1,
        ("follow_ups", "own"): 1,
        ("auto_route", "server_default"): 1,
        ("follow_ups", "workspace_default"): 1,
        ("one_agent", "own"): 1,
    }
    # Every mode and source is reported, so a chart's line drops to zero.
    assert len(readings) == 12


async def _no_default(_session: object, _tenant_id: str) -> RoutingMode | None:
    return None


def test_a_stale_sample_is_not_reported() -> None:
    now = [0.0]
    gauge = RoomRoutingGauge(
        server_default=RoutingMode.FOLLOW_UPS,
        workspace_default=_no_default,  # type: ignore[arg-type]
        sample_seconds=60,
        clock=lambda: now[0],
    )
    assert list(gauge.readings()) == []

    gauge._sample = _Sample(Counter({("follow_ups", "server_default"): 3}), 0.0)
    now[0] = 240
    assert len(list(gauge.readings())) == 12
    now[0] = 241
    assert list(gauge.readings()) == []
