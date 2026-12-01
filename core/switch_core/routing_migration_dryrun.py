"""Print what the room routing migration (revision `3f7ef60b3c12`) does to
each room, changing nothing.

Run where switch-core runs, with its configuration (or `--database-url`),
before upgrading:

    uv run --project core python -m switch_core.routing_migration_dryrun

For every workspace it prints its default routing as it stands, and for
every room its older switches (`auto_route_on`, `follow_ups_off`,
`main_agent_id`), the routing mode it gets, and a note wherever the mode
behaves differently from before, for someone to review. Each workspace is read
in its own read-only transaction, rolled back.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from switch_core.config import SwitchConfig
from switch_core.db.engine import create_engine_from_config
from switch_core.db.models import Agent, Room, Tenant, room_agents
from switch_core.db.session_scope import tenant_session
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.decision.routing import (
    AUTO_ROUTE_ON_KEY,
    FOLLOW_UPS_OFF_KEY,
    MAIN_AGENT_KEY,
    ROUTING_KEY,
    RoomRouting,
    RoutingMode,
    legacy_routing_in,
    room_routing_in,
)


@dataclass(frozen=True)
class RoomPlan:
    """What the migration does to one room: `after` is its own routing
    choice once migrated (None: it follows the defaults), `already` whether
    it had `routing` before, and `notes` what behaves differently."""

    after: RoomRouting | None
    already: bool
    notes: tuple[str, ...]


def plan_room(
    metadata: Mapping[str, object] | None,
    *,
    agent_names: Mapping[str, str],
    room_agent_ids: frozenset[str],
) -> RoomPlan:
    """The plan for a room with this metadata, whose agents are
    `room_agent_ids`; `agent_names` names agents by id."""
    meta = metadata or {}
    if meta.get(ROUTING_KEY) is not None:
        return RoomPlan(after=room_routing_in(meta), already=True, notes=())
    after = legacy_routing_in(meta)
    auto_route = meta.get(AUTO_ROUTE_ON_KEY)
    follow_ups_off = meta.get(FOLLOW_UPS_OFF_KEY) is True
    notes: list[str] = []
    if after is not None and after.mode is RoutingMode.ONE_AGENT:
        assert after.agent_id is not None
        if auto_route is True:
            notes.append(
                "auto-route was on too, and did not act while the agent was "
                "assigned; it is dropped"
            )
        if after.agent_id not in agent_names:
            notes.append("the assigned agent no longer exists, so nobody receives")
        elif after.agent_id not in room_agent_ids:
            notes.append("the assigned agent is not in the room, so nobody receives")
    elif after is not None and after.mode is RoutingMode.AUTO_ROUTE and follow_ups_off:
        notes.append(
            "follow-ups were off, so channel follow-ups did not apply; under "
            "Auto-route they do"
        )
    elif after is None and follow_ups_off:
        notes.append(
            "follow-ups were off but the room never chose auto-route; it follows "
            "the defaults, where follow-ups apply"
        )
    return RoomPlan(after=after, already=False, notes=tuple(notes))


def _switches(metadata: Mapping[str, object] | None, names: Mapping[str, str]) -> str:
    meta = metadata or {}

    def shown(value: object) -> str:
        return "-" if value is None else str(value).lower()

    main_agent = meta.get(MAIN_AGENT_KEY)
    assigned = (
        "-"
        if not isinstance(main_agent, str)
        else f"{names.get(main_agent, 'unknown agent')} ({main_agent})"
    )
    return (
        f"auto_route_on={shown(meta.get(AUTO_ROUTE_ON_KEY))} "
        f"follow_ups_off={shown(meta.get(FOLLOW_UPS_OFF_KEY))} "
        f"main_agent_id={assigned}"
    )


def _described(choice: RoomRouting | None, names: Mapping[str, str]) -> str:
    if choice is None:
        return "no own mode: follows the workspace default"
    if choice.agent_id is not None:
        return (
            f"{choice.mode.value} {names.get(choice.agent_id, 'unknown agent')} "
            f"({choice.agent_id})"
        )
    return choice.mode.value


async def _report_workspace(
    session: AsyncSession, tenant_id: str, counts: Counter[str]
) -> list[str]:
    await session.execute(text("SET TRANSACTION READ ONLY"))
    tenant = await session.get(Tenant, tenant_id)
    # Read as SQL: run before the upgrade, the table has no `default_routing`.
    has_default = await session.scalar(
        text(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'decision_settings' "
            "AND column_name = 'default_routing')"
        )
    )
    settings = (
        await session.execute(
            text(
                "SELECT backend, "
                + ("default_routing" if has_default else "NULL")
                + " AS default_routing FROM decision_settings "
                "WHERE tenant_id = :tenant_id"
            ),
            {"tenant_id": tenant_id},
        )
    ).first()
    # Filtered by workspace as well as bound to it: run as the database's
    # owner, the tenant policies do not apply.
    names = {
        agent_id: name
        for agent_id, name in await session.execute(
            select(Agent.id, Agent.name).where(Agent.tenant_id == tenant_id)
        )
    }
    members: dict[str, set[str]] = {}
    for room_id, agent_id in await session.execute(
        select(room_agents.c.room_id, room_agents.c.agent_id).where(
            room_agents.c.tenant_id == tenant_id
        )
    ):
        members.setdefault(room_id, set()).add(agent_id)
    rooms = (
        await session.scalars(
            select(Room).where(Room.tenant_id == tenant_id).order_by(Room.name, Room.id)
        )
    ).all()
    default = (
        "server default"
        if settings is None or settings.default_routing is None
        else settings.default_routing
    )
    backend = "-" if settings is None else settings.backend
    lines = [
        f"Workspace {tenant.name if tenant else '?'} ({tenant_id}): "
        f"default routing {default}, decision backend {backend}, "
        f"{len(rooms)} room(s)"
    ]
    if settings is not None and settings.backend == "none":
        lines.append(
            "  note: the backend `none` (auto-route off) becomes the server "
            "default with default routing follow_ups (the decision-settings "
            "migration)"
        )
    for room in rooms:
        plan = plan_room(
            room.metadata_,
            agent_names=names,
            room_agent_ids=frozenset(members.get(room.id, set())),
        )
        mode = "default" if plan.after is None else plan.after.mode.value
        counts[f"already {mode}" if plan.already else mode] += 1
        archived = " [archived]" if room.archived_at is not None else ""
        lines.append(f"  {room.name} ({room.id}){archived}")
        lines.append(f"    before: {_switches(room.metadata_, names)}")
        after = _described(plan.after, names)
        lines.append(
            f"    after:  {after}" + (" (already migrated)" if plan.already else "")
        )
        lines.extend(f"    note: {note}" for note in plan.notes)
        if plan.notes:
            counts["with notes"] += 1
    return lines


async def run(session_factory: async_sessionmaker[AsyncSession]) -> list[str]:
    lines: list[str] = []
    counts: Counter[str] = Counter()
    for tenant_id in await all_tenant_ids(session_factory):
        async with tenant_session(session_factory, tenant_id) as session:
            try:
                lines.extend(await _report_workspace(session, tenant_id, counts))
            finally:
                await session.rollback()
    lines.append("")
    lines.append(
        "Rooms by routing after the migration: "
        + (", ".join(f"{key} {n}" for key, n in sorted(counts.items())) or "none")
    )
    return lines


def _engine(database_url: str | None) -> AsyncEngine:
    if database_url is not None:
        return create_async_engine(database_url, hide_parameters=True)
    return create_engine_from_config(SwitchConfig())  # type: ignore[call-arg]


async def _main(database_url: str | None) -> None:
    engine = _engine(database_url)
    try:
        for line in await run(async_sessionmaker(engine, expire_on_commit=False)):
            print(line)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Print what the room routing migration does to each room, "
        "changing nothing."
    )
    parser.add_argument(
        "--database-url",
        help="postgresql+asyncpg://… to read; by default the server's own "
        "configuration's database",
    )
    args = parser.parse_args(argv)
    asyncio.run(_main(args.database_url))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
