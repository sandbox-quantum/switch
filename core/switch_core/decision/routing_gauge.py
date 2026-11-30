"""How many rooms route each way, as the operator's metrics see it
(`switch.rooms.routing{mode, source}`).

A gauge is read synchronously at collection time and cannot query the
database, so the server samples every workspace's rooms each
`ROUTING_SAMPLE_SECONDS` and this keeps the last sample: which workspaces
there are is asked through the exemption (`all_tenant_ids`), and each one's
rooms are then counted in a session bound to it, one grouped query per
workspace. Archived rooms and direct messages are not counted.

A room's routing is its own choice when its metadata has one (`routing`, or
before that release's migration the old `main_agent_id` / `auto_route_on` /
`follow_ups_off` keys, read the way the migration maps them), else its
workspace's default, else the server's. Every replica samples the same rows,
so every replica reports the same server-wide value: read with max, not sum.
A sample nobody has refreshed for several intervals reports nothing rather
than a number that has stopped being true.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, get_args

from sqlalchemy import func as sql_func
from sqlalchemy import or_, select

from switch_core.db.models import Room
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.room_store import (
    AUTO_ROUTE_ON_KEY,
    FOLLOW_UPS_OFF_KEY,
    MAIN_AGENT_KEY,
)
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.observability.catalogue import ROOMS_ROUTING
from switch_core.observability.metrics import GaugeReading

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

ROUTING_SAMPLE_SECONDS = 60.0
# Intervals a sample may be behind before it is no longer reported.
_STALE_AFTER_SAMPLES = 4

# The room metadata key holding a room's own routing:
# `{"mode": ..., "agent_id": ... | null}`.
ROUTING_KEY = "routing"

Mode = Literal["auto_route", "follow_ups", "mentions_only", "one_agent"]
Source = Literal["own", "workspace_default", "server_default"]
MODES: tuple[str, ...] = get_args(Mode)
SOURCES: tuple[str, ...] = get_args(Source)

# A workspace's default routing, None when it has not chosen one.
WorkspaceDefault = Callable[["AsyncSession", str], Awaitable[str | None]]


@dataclass(frozen=True)
class _RoomKeys:
    """What a room's metadata says about its routing, as the census reads it."""

    mode: str | None
    assigned: bool
    auto_route_on: str | None
    follow_ups_off: str | None


def room_routing(
    keys: _RoomKeys, *, workspace_default: str | None, server_default: Mode
) -> tuple[Mode, Source]:
    """A room's routing mode and where it comes from."""
    if keys.mode in MODES:
        return keys.mode, "own"  # type: ignore[return-value]
    if keys.assigned:
        return "one_agent", "own"
    if keys.auto_route_on == "true":
        return "auto_route", "own"
    if keys.auto_route_on == "false":
        return (
            "mentions_only" if keys.follow_ups_off == "true" else "follow_ups"
        ), "own"
    if workspace_default in MODES:
        return workspace_default, "workspace_default"  # type: ignore[return-value]
    return server_default, "server_default"


@dataclass(frozen=True)
class _Sample:
    counts: Counter[tuple[str, str]]
    taken_at: float


class RoomRoutingGauge:
    def __init__(
        self,
        *,
        server_default: Mode,
        workspace_default: WorkspaceDefault,
        sample_seconds: float,
        clock: Callable[[], float],
    ) -> None:
        self._server_default = server_default
        self._workspace_default = workspace_default
        self._stale_after = sample_seconds * _STALE_AFTER_SAMPLES
        self._clock = clock
        self._sample: _Sample | None = None

    async def sample(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        """Count every workspace's rooms by routing, and keep the totals."""
        counts: Counter[tuple[str, str]] = Counter()
        metadata = Room.metadata_
        query = (
            select(
                metadata[ROUTING_KEY]["mode"].astext.label("mode"),
                metadata[MAIN_AGENT_KEY].astext.is_not(None).label("assigned"),
                metadata[AUTO_ROUTE_ON_KEY].astext.label("auto_route_on"),
                metadata[FOLLOW_UPS_OFF_KEY].astext.label("follow_ups_off"),
                sql_func.count().label("rooms"),
            )
            .where(
                Room.archived_at.is_(None),
                or_(Room.channel_type.is_(None), Room.channel_type != "direct"),
            )
            .group_by("mode", "assigned", "auto_route_on", "follow_ups_off")
        )
        for tenant_id in await all_tenant_ids(session_factory):
            async with tenant_session(session_factory, tenant_id) as session:
                workspace_default = await self._workspace_default(session, tenant_id)
                rows = (
                    await session.execute(query.where(Room.tenant_id == tenant_id))
                ).all()
            for row in rows:
                mode, source = room_routing(
                    _RoomKeys(
                        mode=row.mode,
                        assigned=bool(row.assigned),
                        auto_route_on=row.auto_route_on,
                        follow_ups_off=row.follow_ups_off,
                    ),
                    workspace_default=workspace_default,
                    server_default=self._server_default,
                )
                counts[(mode, source)] += row.rooms
        self._sample = _Sample(counts, self._clock())

    def readings(self) -> Iterator[GaugeReading]:
        sample = self._sample
        if sample is None or self._clock() - sample.taken_at > self._stale_after:
            return
        for mode in MODES:
            for source in SOURCES:
                yield GaugeReading(
                    ROOMS_ROUTING,
                    float(sample.counts[(mode, source)]),
                    {"mode": mode, "source": source},
                )


def server_default_routing(auto_route_default_on: bool) -> Mode:
    """The server's default routing for a room that never chose and whose
    workspace has no default of its own."""
    return "auto_route" if auto_route_default_on else "follow_ups"
