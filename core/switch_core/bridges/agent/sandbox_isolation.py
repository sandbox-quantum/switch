"""Server-side cross-visitor sandbox isolation for shared demo agents.

When an agent has `sandbox_isolated = True` OR is operating in a room that
belongs to a `PublicSandbox` (`room.sandbox_id IS NOT NULL`), Switch Core
enforces hard boundaries on every agent operation:
1. Only room-scoped operations in `SANDBOX_ALLOWED_OPERATIONS` may run
   (default-deny blocks workspace-wide discovery, agent/secret management,
   room creation, etc.).
2. Any targeted `room_id` or `item_id` MUST belong to the exact same
   `sandbox_id` (or the active `room_id` alone when not in a public sandbox).
3. `invite_agent_to_room` inside a public sandbox is restricted to that
   public app's `allowed_agents`.
4. `list_rooms` results are filtered strictly to the active sandbox.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Agent, Plugin, PublicSandbox, Room, RoomItem
from switch_core.db.session_scope import tenant_session
from switch_core.gateway.public_apps import parse_public_config

SANDBOX_ALLOWED_OPERATIONS: frozenset[str] = frozenset(
    {
        "connect_to_room",
        "read_context",
        "post_message",
        "send_targeted_message",
        "list_participants",
        "get_room_detail",
        "list_rooms",
        "list_room_items",
        "get_item_pass",
        "list_item_files",
        "read_item_file",
        "write_item_files",
        "delete_item_file",
        "add_room_item",
        "invite_agent_to_room",
        "download_attachment",
        "send_attachment",
        "list_roles",
        "get_role_detail",
        "assume_role",
        "release_role",
        "load_internal_documents",
        "list_references",
    }
)


@dataclass(frozen=True)
class ActiveSandboxScope:
    """Resolved isolation scope for an agent operation, when isolation applies."""

    active_room_id: str
    sandbox_id: str | None
    allowed_room_ids: frozenset[str]
    allowed_agents: frozenset[str] | None


async def resolve_agent_sandbox_scope(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    agent_id: str,
    active_room_id: str | None,
    target_room_id: str | None,
) -> ActiveSandboxScope | None:
    """Return an `ActiveSandboxScope` if this operation must be sandbox-isolated,
    or `None` for normal non-isolated agent operations.

    Raises `PermissionError` if the agent is marked `sandbox_isolated` but has
    no active room context.
    """
    async with tenant_session(session_factory, tenant_id) as db:
        agent = await db.get(Agent, agent_id)
        if agent is None:
            return None

        anchor_room_id = active_room_id or target_room_id
        active_room = (
            await db.get(Room, anchor_room_id) if anchor_room_id is not None else None
        )

        # Isolation triggers when the agent is explicitly flagged OR when the
        # room itself belongs to a public visitor sandbox.
        in_public_sandbox = (
            active_room is not None and active_room.sandbox_id is not None
        )
        if not agent.sandbox_isolated and not in_public_sandbox:
            return None

        if active_room is None:
            raise PermissionError(
                "This agent is sandbox-isolated and requires an active room context."
            )

        if active_room.sandbox_id is not None:
            sandbox_id = active_room.sandbox_id
            room_ids = list(
                await db.scalars(select(Room.id).where(Room.sandbox_id == sandbox_id))
            )
            allowed_agents: frozenset[str] | None = None
            sandbox = await db.scalar(
                select(PublicSandbox).where(PublicSandbox.id == sandbox_id)
            )
            if sandbox is not None:
                plugin = await db.scalar(
                    select(Plugin).where(Plugin.slug == sandbox.plugin_slug)
                )
                if plugin is not None:
                    pub = parse_public_config(plugin.public_config)
                    if pub.allowed_agents:
                        allowed_agents = frozenset(pub.allowed_agents)
            return ActiveSandboxScope(
                active_room_id=active_room.id,
                sandbox_id=sandbox_id,
                allowed_room_ids=frozenset(room_ids),
                allowed_agents=allowed_agents,
            )

        # Agent is explicitly marked `sandbox_isolated` in a non-sandbox room:
        # lock strictly to the active room alone.
        return ActiveSandboxScope(
            active_room_id=active_room.id,
            sandbox_id=None,
            allowed_room_ids=frozenset({active_room.id}),
            allowed_agents=None,
        )


async def enforce_sandbox_before_operation(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    scope: ActiveSandboxScope,
    operation: str,
    arguments: dict[str, Any],
) -> None:
    """Validate operation name, target `room_id`, target `item_id`, and
    `invite_agent_to_room` target against `scope`."""
    if operation not in SANDBOX_ALLOWED_OPERATIONS:
        raise PermissionError(
            f"Operation {operation!r} is not permitted in a sandbox-isolated turn."
        )

    target_room_id = arguments.get("room_id")
    if isinstance(target_room_id, str) and target_room_id:
        if target_room_id not in scope.allowed_room_ids:
            raise PermissionError(
                "Cross-sandbox room access is forbidden for this agent."
            )

    target_item_id = arguments.get("item_id")
    if isinstance(target_item_id, str) and target_item_id:
        async with tenant_session(session_factory, tenant_id) as db:
            item_room_id = await db.scalar(
                select(RoomItem.room_id).where(RoomItem.id == target_item_id)
            )
        if item_room_id is not None and item_room_id not in scope.allowed_room_ids:
            raise PermissionError(
                "Cross-sandbox room item access is forbidden for this agent."
            )

    if operation == "invite_agent_to_room" and scope.allowed_agents is not None:
        agent_name = arguments.get("agent_name")
        if isinstance(agent_name, str) and agent_name not in scope.allowed_agents:
            raise PermissionError(
                f"Agent {agent_name!r} is not allowed in this public sandbox."
            )


def filter_sandbox_result(
    *,
    scope: ActiveSandboxScope,
    operation: str,
    result: Any,
) -> Any:
    """Filter `list_rooms` results to only rooms inside `scope`."""
    if operation == "list_rooms" and isinstance(result, list):
        return [
            entry
            for entry in result
            if isinstance(entry, dict)
            and str(entry.get("id") or entry.get("room_id") or "")
            in scope.allowed_room_ids
        ]
    return result
