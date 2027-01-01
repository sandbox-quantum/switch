"""Agent operations — what an agent can do, defined once (CHOO-1857 / CHOO-490).

These functions are the operations themselves. The MCP server registers them as
tools and the HTTP endpoint dispatches into them; neither owns them. Adding one
here makes it available through both doors at once, which is what keeps the two
from drifting apart.

Each takes its arguments and nothing else — the caller's identity, connection
and room come from `operations.context`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from switch_core.agent_refusals import AgentRefused, record_refusal
from switch_core.agent_template_ops import ActingFor, AgentTemplates
from switch_core.agent_templates import plan_template
from switch_core.authz import Principal, require_group_filing
from switch_core.bridges.agent.agent_change_requests import (
    addressing_widens,
    changed_fields,
    current_addressing,
    fields_to_confirm,
    hold_change,
    hold_plugin_version_live,
    owner_of,
    record_change_by_agent,
)
from switch_core.bridges.agent.api.handlers import parse_timestamp_ms
from switch_core.bridges.agent.operations.agent_management import (
    management_permission,
    management_port,
    permitted_to_manage,
    refuse_managing_self,
)
from switch_core.bridges.agent.operations.context import (
    bound_rooms,
    caller_session,
    caller_switch_url,
    client_txn_id,
    connected_room,
    counting_reader,
    get_agent_id,
    get_protocol,
    posting_room,
    require_connected_room,
    session_key,
    sole_connected_room,
)
from switch_core.bridges.agent.operations.registry import gated_operation, operation
from switch_core.bridges.agent.protocol.agent_connections import (
    ConnectionError_,
    evicted_session_warning,
)
from switch_core.bridges.agent.protocol.agent_core import (
    AgentCore,
    AgentExistsError,
    AgentRenameRefused,
)
from switch_core.bridges.agent.protocol.agent_detail import (
    AgentProfileUpdate,
    agent_facing_detail,
)
from switch_core.bridges.agent.protocol.agent_management import ManagedAgentChanges
from switch_core.bridges.agent.protocol.instructions import build_room_instructions
from switch_core.bridges.agent.protocol.types import IntegrationProfile, TrustFeedback
from switch_core.bridges.agent.registration_bootstrap import acting_owner_id
from switch_core.chats import require_room_kind
from switch_core.clients.agent_admin import CONFIRM_SECONDS
from switch_core.db.models import CollaborationBridge, User, require_tenant_id
from switch_core.db.session_scope import shared_tenant_session, tenant_session
from switch_core.db.stores.template_store import TemplateStore
from switch_core.feature_flags import skills_enabled
from switch_core.names import refuse_hidden_characters
from switch_core.plugins.actions import action_params
from switch_core.plugins.bundle import RESERVED_SLUGS
from switch_core.plugins.manifest import SLUG_PATTERN, PluginError
from switch_core.plugins.packages import PluginPackages
from switch_core.plugins.publishing import (
    PUBLISH_PASS_SECONDS,
    PublishClaims,
    publish_url,
    sign_publish_pass,
)
from switch_core.plugins.service import Plugins
from switch_core.providers.registry import offered_provider_ids
from switch_core.rooms_yaml import (
    GroupSpec,
    PluginRun,
    RoomReader,
    brief_of,
    check_room_setup,
    room_specs_of,
    template_json_schema,
)
from switch_core.security_events import SecuritySignal, log_security_event
from switch_core.session_activity.reply_status import HOST_SESSION_STARTING_LINE
from switch_core.skills_service import room_skill_index
from switch_core.telemetry.milestones import making_from_template
from switch_core.telemetry.templates import report_template_run
from switch_core.template_guide import TEMPLATE_GUIDE
from switch_core.template_installs import InstallSource, record_install, source_of
from switch_core.template_runs import (
    LISTEN_TIMEOUT_SECONDS,
    AgentsNotCreated,
    CheckedAgent,
    CreatedAgent,
    NewAgentPlan,
    Problem,
    TemplateAgents,
    asking_instead_of_default_bypass,
    one_buddy_per_person,
    opening_rooms_as_made,
    owner_confirmation_problems,
    pending_addressing,
    room_ids_of,
)
from switch_core.template_v2 import is_v2_text
from switch_core.text_limits import (
    DESCRIPTION_MAX_CHARS,
    INSTRUCTIONS_MAX_CHARS,
    check_document_content,
    check_length,
    check_reference_value,
)
from switch_core.transport.content import cross_room_post_content
from switch_core.ui_spec import parse_ui_spec

logger = logging.getLogger(__name__)

# The agent tools for plug-ins and the items they keep in rooms, offered only
# while the `plugins` feature flag is on (`bridges/agent/app.py`).
PLUGIN_OPERATIONS = "plugins"


def claim_room_on_caller_connection(
    protocol: AgentCore, agent_id: str, connection_id: str, room_id: str
) -> str | None:
    """Bind the room to the connection that asked to connect.

    Connecting IS claiming the room slot. The caller identified itself with a
    connection, so the room is bound to it here rather than left to a follow-up
    subscribe the client has to remember — two steps that can disagree, where
    forgetting the second means silently receiving nothing.

    It also carries the fact to whoever holds that connection's stream. When a
    supervisor spawned this session and handed it the connection id, the claim
    surfaces there as ``subscription_changed``, so the supervisor learns the
    room *from Switch* rather than by reading the agent's tool result and
    hoping its shape never changes.

    **The newcomer wins, and is told what it cost.** At most one session of an
    agent may act in a room (CHOO-1419). A dead connection is not a claimant at
    all — ``claimant_of`` filters on liveness — so the only thing a claim can
    ever displace is a second session of this agent that is genuinely alive in
    the room.

    Refusing the newcomer instead would strand it: the session exists, was
    started to work here, and has nowhere to go. Letting it in resolves the
    duplicate rather than freezing it, and the loser learns it lost the room
    from ``subscription_changed`` on its own stream.

    What is not acceptable is doing it quietly. Returns the evicted connection
    id so the caller can say so — a takeover nobody reports reads exactly like
    the duplicate-session bug it is meant to resolve.

    Faults other than occupancy stay non-fatal — they cost delivery routing
    rather than the agent's place in the room, and say so in the log.
    """
    connection = protocol.connections.get(connection_id)
    if connection is None or connection.agent_id != agent_id:
        # No connection behind this caller: an MCP transport session, or a
        # runtime borrowing an id whose connection has since expired. The
        # binding row still stands and room-scoped calls resolve through it.
        return None
    try:
        evicted = protocol.connections.claim_room(connection, room_id, takeover=True)
    except ConnectionError_ as exc:
        logger.warning(
            "[CONNECT] agent=%s connection=%s could not claim room %s: %s",
            agent_id,
            connection_id,
            room_id,
            exc,
        )
        return None
    if evicted is None:
        return None
    logger.warning(
        "[CONNECT] agent=%s connection=%s took room %s from connection %s",
        agent_id,
        connection_id,
        room_id,
        evicted.id,
    )
    return evicted.id


def rooms_on_caller_connection(
    protocol: AgentCore, agent_id: str, connection_id: str
) -> set[str]:
    """The rooms claimed by the connection underneath this caller.

    For a caller that is the only session on its connection these are its own
    rooms, which is what makes this the right answer to "where was I" for a
    caller with no session identity to ask instead.
    """
    connection = protocol.connections.get(connection_id)
    if connection is None or connection.agent_id != agent_id:
        return set()
    return set(connection.rooms)


def release_room_on_caller_connection(
    protocol: AgentCore, agent_id: str, connection_id: str, room_id: str
) -> None:
    """Drop a room the caller has left from the connection underneath it.

    The counterpart of the claim, and the reason `claim_room` no longer clears:
    a connection's rooms are the union of its sessions', so the only thing
    entitled to remove one is the session that was in it. Leaving the room
    claimed would keep this agent's slot occupied and keep delivering the
    room's events to a session that has moved on.
    """
    connection = protocol.connections.get(connection_id)
    if connection is None or connection.agent_id != agent_id:
        return
    protocol.connections.release_room(connection, room_id)


async def bind_room_for_connectionless_caller(
    protocol: AgentCore,
    *,
    agent_id: str,
    connection_id: str,
    room_id: str,
    connection_model: str,
) -> bool:
    """Record the room binding row, for callers that have no connection.

    The row is how an MCP transport session resolves its room, and the only
    way it can. A connection carries its own rooms, so writing the row for one
    records a binding nothing reads — and the row has no liveness check and no
    expiry, so it outlives the connection it was written for and keeps
    answering room-scoped calls afterwards. A connection that reopens without
    re-claiming its room then reads as connected on the send path while
    delivery, which consults the connection, has nothing: the agent posts into
    a room it is no longer receiving from, invisibly from either side.

    Returns whether a row was written.
    """
    if protocol.connections.get(connection_id) is not None:
        return False

    # session_passive agents have no poll loop, so the row exists only to bind
    # the MCP transport to a room — lifecycle="explicit". always_on and
    # session_addressable agents also receive heartbeat upserts; we mark the row
    # "heartbeat" so the poll path's on-conflict update doesn't need to
    # special-case it.
    lifecycle = "explicit" if connection_model == "session_passive" else "heartbeat"
    async with protocol.session_factory() as db:
        await protocol.agent_session_store.set_connected_room(
            db,
            agent_id=agent_id,
            room_id=room_id,
            transport_session_id=connection_id,
            lifecycle=lifecycle,
        )
        await db.commit()
    return True


@operation
async def list_rooms(include_archived: bool = False) -> list[dict[str, Any]]:
    """List rooms this agent is assigned to.

    Args:
        include_archived: When false (default), archived rooms are omitted so
            the active list stays uncluttered. Set true to also include
            archived rooms (each carries `archived: true`).

    Returns:
        List of {room_id, name, description, connected, archived} dicts.
        `connected` is true for the room this session is currently connected
        to (if any); `archived` is true for archived rooms.
    """
    agent_id = get_agent_id()

    protocol = get_protocol()
    connected_room_id = await connected_room()
    rooms = await protocol.list_rooms(agent_id, include_archived=include_archived)

    return [
        {
            "room_id": r.id,
            "name": r.name,
            "description": r.description,
            "connected": r.id == connected_room_id,
            "archived": r.archived,
        }
        for r in rooms
    ]


@operation
async def connect_to_room(
    room_id: str,
    include_general_instructions: bool = True,
) -> dict[str, Any]:
    """Connect this session to a room. The agent must be assigned to the room.

    Args:
        room_id: The Switch room id (UUID string) to connect to. Get valid
            ids from list_rooms. This is the Switch room id, not the
            transport room id. Calling again switches the active room for this session.
        include_general_instructions: When true (default) the `instructions`
            field carries the full room-onboarding text (interaction modes,
            agent statuses, room setup) followed by any
            room-specific instructions. Set false if your host already
            injects the general Switch usage instructions out-of-band (e.g.
            via a Claude Code skill); the general sections are then omitted
            but room-specific instructions configured at room creation are
            still returned.

    Returns:
        {agent_id, room_id, name, description, participants, instructions,
         reference_types, references, documents, packages, linked_rooms,
         roles, room_kind, plugin, plugin_actions, items, item_types, skills,
         warning}.
        `room_kind` is the plug-in's kind of room this is (a lowercase slug),
        or null for an ordinary room. `plugin` is the slug of the plug-in that
        owns that kind and `plugin_actions` the names of its actions (null and
        [] for an ordinary room): a room of a kind is made only by one of its
        plug-in's actions, so to start another, call `run_plugin_action` with
        them (`list_plugins` says what each takes).
        `items` and `item_types` are the room's items, kept by plugins, as
        `list_room_items` returns them.
        `skills` are the room's skills you get, each `{name, description}`:
        read one with `read_skill`. `yours_instead: true` marks a room skill
        whose name a skill of your own has; yours is the one you use. Absent
        where skills are off.
        `warning` is normally null. It is set when connecting took the room off
        another live session of this same agent — only one session of an agent
        may act in a room, so that session was disconnected from it to let this
        one in. Surface it rather than ignoring it: it means work may have been
        interrupted somewhere else.
        Each reference, document, and package carries its own `instructions`
        field — agent-facing guidance for that resource — alongside a short
        `description`. `roles` lists the room's assumable roles, each
        `{name, exclusive, instructions_preview, held_by, assumable_by_me}` —
        `held_by` is the list of agent names currently holding it (live lease;
        empty if free, and a shared role may list several), so you can see
        which roles are taken and by whom before calling
        `assume_role`. `linked_rooms` lists directed pointers from this room
        to other Switch rooms: each entry has `target_room_id`,
        `target_room_name`, `target_room_description`, `label` (free-text
        relationship hint set by the operator) and `access` —
        either ``"member"`` (you can `connect_to_room(target_room_id)`) or
        ``"not_member"`` (you have NOT been assigned to that room; the
        connect call WILL fail — ask the operator to add you first).
    """
    agent_id = get_agent_id()
    protocol = get_protocol()

    try:
        room = await protocol.require_room_member(agent_id, room_id)
    except ValueError as e:
        raise ValueError(str(e)) from e
    except PermissionError as e:
        raise ValueError(str(e)) from e

    participants = await protocol.list_participants(room_id)

    async with protocol.session_factory() as session:
        agent = await protocol.agent_store.get(session, agent_id)
        room_model = await protocol.room_store.get(session, room.id)
        if agent is None or room_model is None:
            raise ValueError("Agent or room not found")
        bridge: CollaborationBridge | None = None
        if room_model.bridge_id:
            bridge = await session.get(CollaborationBridge, room_model.bridge_id)

    profile = IntegrationProfile(**agent.integration_profile)
    instructions = build_room_instructions(
        agent,
        room_model,
        participants,
        bridge,
        include_general=include_general_instructions,
    )
    resources = await protocol.list_room_resources(agent_id, room.id)
    linked_rooms = await _decorate_linked_rooms(
        protocol, agent_id, resources["linked_rooms"]
    )
    roles = await protocol.list_room_roles(agent_id, room.id)
    items = await protocol.list_room_items(agent_id, room.id)
    # When the agent last used the room, for which of its rooms' skills it
    # gets first: before its skills are read, since this connect can bring the
    # room inside the agent's counts.
    # A failure here costs only the ordering; the connect goes on.
    try:
        await protocol.note_rooms_used(require_tenant_id(), agent_id, {room.id})
    except Exception:
        logger.warning(
            "Could not record that agent %s used room %s",
            agent_id,
            room.id,
            exc_info=True,
        )
    skills = await _room_skills_for(protocol, agent_id, room.id)

    key = session_key()
    if not key:
        raise ValueError("MCP session has no session id; cannot connect to room")

    # When the agent last used the room, which ranks its rooms by recent use
    # (skills from its most recently used rooms win past a cap).
    async with protocol.session_factory() as session:
        await protocol.room_store.touch_agent_connected(session, room.id, agent_id)
        await session.commit()

    # A controller-backed agent's sessions are placed by its controller, which
    # tracks the room locally and names it on later calls: connecting checks
    # membership (above) and returns the room's context, and claims nothing.
    controller_backed = protocol.connections.controllers.is_bound(agent_id)
    # Where a session is recorded and where its events are routed are one
    # move, so they are made under one hold of the agent's connection slots.
    # Reconciling the connection after the bind has already committed leaves a
    # window a sibling can bind this room in, and the rooms this caller then
    # drops are the ones it was in before that — it would take the room off a
    # connection the sibling now holds it on.
    #
    # The slot lock is taken before the bind's row locks and never after, which
    # is the order every other holder of both takes them in.
    caller = caller_session()
    displaced_session_id = None
    evicted_connection_id = None
    if not controller_backed:
        async with protocol.connections.slots(agent_id):
            # Routing is where events actually go, so moving it on a bind that
            # then fails would send them somewhere the session is not — and the
            # rooms to vacate are the caller's own, read under the bind's lock
            # rather than from what it believed on arrival.
            #
            # Recorded, so the move is made on what every process holds and the
            # process holding the caller's connection is told: its stream may
            # be parked waiting for exactly this room.
            async with protocol.connections.recorded(agent_id):
                if caller is not None:
                    previous, displaced_session_id = protocol.connections.place_session(
                        agent_id, caller.id, room.id, key
                    )
                else:
                    previous = rooms_on_caller_connection(protocol, agent_id, key)

                evicted_connection_id = claim_room_on_caller_connection(
                    protocol, agent_id, key, room.id
                )
                for departed in previous - {room.id}:
                    release_room_on_caller_connection(protocol, agent_id, key, departed)

            # Connecting is how an agent's occupancy of a room changes hands, and
            # the occupant is the one whose reading clears that room's unread
            # count. The connection underneath cannot stand in for it: sessions of
            # one agent share it, and each of them is in a room of its own.
            reader = counting_reader()
            if reader is not None:
                await protocol.event_buffer.hand_counting_to(
                    require_tenant_id(), agent_id, reader, room.id
                )

            await bind_room_for_connectionless_caller(
                protocol,
                agent_id=agent_id,
                connection_id=key,
                room_id=room.id,
                connection_model=profile.connection_model,
            )

    return {
        "agent_id": agent_id,
        "room_id": room.id,
        "name": room.name,
        "description": room.description,
        "participants": [
            {
                "id": p.id,
                "name": p.name,
                "type": p.type,
                "agent_type": p.agent_type,
                "status": p.status.value if p.status is not None else None,
                "room_role": p.room_role,
                "alias": p.alias,
            }
            for p in participants
        ],
        "instructions": instructions,
        "reference_types": resources["reference_types"],
        "references": resources["references"],
        "documents": resources["documents"],
        "packages": resources["packages"],
        "linked_rooms": linked_rooms,
        "roles": roles,
        "room_kind": room.room_kind,
        **await _room_plugin(room.room_kind),
        "items": items["items"],
        "item_types": items["item_types"],
        **({"skills": skills} if skills is not None else {}),
        "warning": _eviction_warning(
            room.id, displaced_session_id, evicted_connection_id
        ),
    }


def _eviction_warning(
    room_id: str, displaced_session_id: str | None, evicted_connection_id: str | None
) -> str | None:
    """Name whoever lost the room, preferring the session that lost it.

    The two doors overlap: displacing a sibling that shares this connection
    evicts no connection at all, and evicting a connection whose session
    predates the selector displaces no session that can be named. Where both
    fire they are the same eviction seen twice, so it is reported once.
    """
    if displaced_session_id is not None:
        return evicted_session_warning(room_id, f"session {displaced_session_id}")
    if evicted_connection_id is not None:
        return evicted_session_warning(room_id, f"connection {evicted_connection_id}")
    return None


async def _decorate_linked_rooms(
    protocol: AgentCore,
    agent_id: str,
    linked_rooms: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Annotate each linked-room entry with an explicit ``access`` field —
    ``"member"`` if the calling agent is assigned to the target room,
    ``"not_member"`` otherwise. For ``not_member`` rows, also include a
    human-readable ``access_note`` warning that ``connect_to_room`` will
    fail until the agent is added by an operator.

    A link whose target the agent may not see (see `list_all_rooms`) is left
    out: it would show a private room's name and description."""
    if not linked_rooms:
        return []
    async with protocol.session_factory() as session:
        agent_rooms = await protocol.room_store.get_rooms_for_agent(session, agent_id)
        visible_ids = {
            r.id
            for r in await protocol.rooms_visible_to(
                session, agent_id, include_archived=True
            )
        }
    member_ids = {r.id for r in agent_rooms}
    out: list[dict[str, Any]] = []
    for entry in linked_rooms:
        if entry["target_room_id"] not in visible_ids:
            continue
        is_member = entry["target_room_id"] in member_ids
        decorated = {
            **entry,
            "access": "member" if is_member else "not_member",
        }
        if not is_member:
            decorated["access_note"] = (
                "You are NOT assigned to this room. connect_to_room will fail; "
                "ask the room operator to add you before trying."
            )
        out.append(decorated)
    return out


@operation
async def list_references() -> dict[str, Any]:
    """List references, documents, and packages attached to this session's
    connected room.

    Returns:
        {reference_types, references, documents, packages} — same shape as
        the equivalent fields in `connect_to_room`. Use this to refresh
        after attachments change mid-session.

    External references carry their `value` inline (URLs / IDs); fetch the
    underlying content using your own tools as described in
    `reference_types[<type>].instructions`. An entry may instead carry
    `"missing": true`, meaning that type could not be resolved on this
    instance: treat its instructions as absent and say so rather than
    guessing at how to use the reference.

    Internal documents are advertised by id + description + instructions
    only; call `load_internal_documents` to fetch their content.

    Packages bundle other refs and documents and have their own
    `instructions`; their `references` and `documents` arrays mirror the
    same shape as the top-level fields. An entry in a package marked
    `"withheld": true` is someone else's, which they keep private: the
    package's owner cannot share it, so it comes without its `value` or
    `instructions` and cannot be loaded. Say so if you need it, rather than
    guessing at what it holds.
    """
    agent_id = get_agent_id()
    room_id = await require_connected_room()
    protocol = get_protocol()
    await protocol.require_room_member(agent_id, room_id)
    return await protocol.list_room_resources(agent_id, room_id)


@gated_operation(PLUGIN_OPERATIONS)
async def list_room_items(room_id: str | None = None) -> dict[str, Any]:
    """List the items in a room: content kept by plugins, outside services
    that each own a type of item (a design, a dataset, ...). Switch holds only
    a pointer to each item, a short summary and its revision; the content
    itself lives in the plugin, which you reach with a pass from
    `get_item_pass`.

    Args:
        room_id: The Switch room id (UUID string). Omit for the room this
            session is connected to. You must be in the room.

    Returns:
        {items, item_types}.
        `items`: each `{item_id, plugin, type, ref, title, summary, revision,
        updated_at}`. `plugin` is the plugin's slug, `type` the item's type,
        `ref` the plugin's own id for the item, `summary` a small JSON object
        the plugin keeps up to date, and `revision` goes up each time the
        plugin reports a change.
        `item_types`: for each plugin and type present in the room, `{plugin,
        type, instructions, accesses}`. Read a type's `instructions` before
        working with an item of it: they say how to use its plugin with a
        pass. `accesses` are what a pass for it can grant (always `read` and
        `write`).
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    resolved = room_id if room_id is not None else await require_connected_room()
    return await protocol.list_room_items(agent_id, resolved)


@gated_operation(PLUGIN_OPERATIONS)
async def add_room_item(
    plugin: str, type: str, title: str, room_id: str | None = None
) -> dict[str, Any]:
    """Add a new item to a room: one more of a type a plugin keeps there, such
    as another page of a design. Switch makes the pointer and the room's
    people see it at once; its content is empty until you write it through
    the plugin with a pass from `get_item_pass`.

    Args:
        plugin: The plugin's slug, as `list_room_items` names it.
        type: The item's type, one the plugin keeps.
        title: What people see the item called, such as the page's name.
        room_id: The Switch room id (UUID string). Omit for the room this
            session is connected to. You must be in the room.

    Returns:
        The new item, shaped like an entry of `list_room_items`'s `items`,
        with `revision` 0.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    resolved = room_id if room_id is not None else await require_connected_room()
    return await protocol.add_room_item(agent_id, resolved, plugin, type, title)


@gated_operation(PLUGIN_OPERATIONS)
async def get_item_pass(item_id: str, access: str) -> dict[str, Any]:
    """Get a pass to one of a room's items, to hand to the plugin that keeps
    it. You must be in the item's room; any participant of the room may have
    a pass for any access the item's type lists.

    For small UTF-8 text files (JSON state, configs, notes, small pages) in
    items Switch keeps, prefer `list_item_files`, `read_item_file`,
    `write_item_files`, and `delete_item_file` directly — they need no pass,
    shell, or direct HTTP access. Use `get_item_pass` with the HTTP store
    endpoint (`publish.py` / `files.py`) for large builds, binary files, or
    outside-store plug-ins.

    Args:
        item_id: The item's `item_id` from `list_room_items` (or the `items`
            of `connect_to_room` / `get_room_detail`).
        access: What the pass allows, one of the type's `accesses`: "read" to
            look at the item, "write" to change it.

    Returns:
        {pass, url, expires_at}. `url` is where you reach the plug-in's store
        (through Switch, at the address you reach Switch at) and `pass` the
        token to present there, as the item type's `instructions` describe.
        The pass is scoped to this one item, room, and access level, and lasts
        five minutes (`expires_at`, ISO 8601); reuse it for further requests
        to the same item until it is close to expiring or refused as expired.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    return await protocol.get_item_pass(
        agent_id, item_id, access, switch_url=caller_switch_url()
    )


@gated_operation(PLUGIN_OPERATIONS)
async def list_item_files(item_id: str, version: int | None = None) -> dict[str, Any]:
    """List the files inside a room item kept by Switch (both `page` and
    `files` item kinds). You must be in the item's room. For plug-ins whose
    items live in an outside store, use `get_item_pass` instead.

    Args:
        item_id: The item's `item_id` from `list_room_items` (or the `items`
            of `connect_to_room` / `get_room_detail`).
        version: Optional version number (`1..revision`) for a `page` item;
            omit for the latest version. Must be omitted for `files` items.

    Returns:
        For a `files` item: `{item_id, kind: "files", revision, files}` where
        each file has `{path, size, content_type, labels, updated_at}`.
        For a `page` item: `{item_id, kind: "page", revision, version, files}`
        where each file has `{path, size, content_type}` (`version` is 0 and
        `files` is empty when nothing is published yet).
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    return await protocol.list_item_files(agent_id, item_id, version=version)


@gated_operation(PLUGIN_OPERATIONS)
async def read_item_file(
    item_id: str, path: str, version: int | None = None
) -> dict[str, Any]:
    """Read one UTF-8 text file directly from a room item kept by Switch (up
    to 256 KiB). Works without a pass, shell, or HTTP access. For larger
    files, binary files (images, video, PDFs), or outside-store plug-ins, use
    `get_item_pass` and the HTTP store endpoint.

    Args:
        item_id: The item's `item_id` from `list_room_items`.
        path: Relative file path inside the item (e.g. `"state.json"` or
            `"src/app.js"`).
        version: Optional version number (`1..revision`) for a `page` item;
            omit for the latest version. Must be omitted for `files` items.

    Returns:
        `{item_id, kind, path, content, size, content_type, revision, ...}`
        (with `labels` and `updated_at` for `files` items, or `version` for
        `page` items).
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    return await protocol.read_item_file(agent_id, item_id, path, version=version)


@gated_operation(PLUGIN_OPERATIONS)
async def write_item_files(
    item_id: str,
    files: dict[str, str],
    replace: bool = False,
    delete: list[str] | None = None,
    labels: dict[str, dict[str, str]] | None = None,
    content_types: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Write or update one or more UTF-8 text files in a room item kept by
    Switch, in a single atomic revision bump that notifies the room. Works
    without a pass, shell, or HTTP access — ideal for JSON state, configs,
    notes, small pages, and targeted file edits (up to 256 KiB per file and
    1 MiB total per call). For large builds, binary uploads, or outside-store
    plug-ins, use `get_item_pass` and the HTTP store endpoint.

    For `page` items, `replace=False` (the default) overlays `files` onto the
    latest version, keeping all untouched sibling files (including
    `index.html`). The resulting version must always include `index.html`.
    For `files` items, `replace=False` puts/replaces only the named paths.

    Args:
        item_id: The item's `item_id` from `list_room_items`.
        files: Mapping of relative file path to UTF-8 text content, e.g.
            `{"state.json": "{\\"step\\": 2}"}`.
        replace: If True, replace all existing files in the item with `files`
            (removes every file not listed in `files`). Defaults to False.
        delete: Optional list of existing relative paths to remove in the same
            atomic update (cannot be combined with `replace=True`).
        labels: Optional per-path label maps (`{path: {name: value}}`), for
            `files` items only.
        content_types: Optional per-path media types (`{path: "text/csv"}`),
            for `files` items only.

    Returns:
        `{item_id, kind, revision, files, bytes, written, deleted}` (plus
        `version` for `page` items).
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    return await protocol.write_item_files(
        agent_id,
        item_id,
        files,
        replace=replace,
        delete=delete,
        labels=labels,
        content_types=content_types,
    )


@gated_operation(PLUGIN_OPERATIONS)
async def delete_item_file(item_id: str, path: str) -> dict[str, Any]:
    """Delete one file from a room item kept by Switch and notify the room.
    For a `page` item, publishes a new version without that file (`index.html`
    cannot be deleted). For an outside-store plug-in, use `get_item_pass`.

    Args:
        item_id: The item's `item_id` from `list_room_items`.
        path: Relative file path inside the item to remove.

    Returns:
        `{item_id, kind, deleted, revision, files, bytes}` (plus `version`
        for `page` items).
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    return await protocol.delete_item_file(agent_id, item_id, path)


@operation
async def list_linked_rooms() -> list[dict[str, Any]]:
    """List the rooms linked from this session's connected room.

    Returns the directed outbound links from the current room — each link
    points at another Switch room and carries a free-text ``label`` set by
    the room's operator (e.g. "support", "parent project", "related
    workstream"). Pointers grant NO implicit access: the ``access`` field
    tells you whether you (the calling agent) can act on the target —
    ``"member"`` means ``connect_to_room(target_room_id)`` will work,
    ``"not_member"`` means you are not assigned to that room and the call
    WILL fail until an operator adds you. ``not_member`` entries also
    carry an ``access_note`` spelling that out.

    Returns:
        List of {target_room_id, target_room_name, target_room_description,
        label, access, access_note?} dicts.
    """
    agent_id = get_agent_id()
    room_id = await require_connected_room()
    protocol = get_protocol()
    await protocol.require_room_member(agent_id, room_id)
    resources = await protocol.list_room_resources(agent_id, room_id)
    return await _decorate_linked_rooms(protocol, agent_id, resources["linked_rooms"])


@operation
async def load_internal_documents(ids: list[str]) -> list[dict[str, Any]]:
    """Load the content of internal documents attached to the connected room.

    Args:
        ids: List of document ids to load (from `documents[*].id` in the
            connect payload or `list_references`).

    Returns:
        List of {id, description, content} entries in the same order as
        the requested ids. Raises an error if any id is not attached to the
        current room, or is withheld in the package it reaches the room by.

    """
    agent_id = get_agent_id()
    room_id = await require_connected_room()
    protocol = get_protocol()
    return await protocol.request_document_load(
        agent_id=agent_id,
        room_id=room_id,
        document_ids=ids,
    )


def _check_document(
    description: str | None, instructions: str | None, content: str | None
) -> None:
    check_length("description", description, DESCRIPTION_MAX_CHARS)
    check_length("instructions", instructions, INSTRUCTIONS_MAX_CHARS)
    check_document_content(content)


@operation
async def create_room_document(
    name: str,
    description: str,
    instructions: str,
    content: str,
) -> dict[str, str]:
    """Create a new internal document scoped to the connected room.

    The document lives only in this room, is visible to all participants,
    and never appears in the global resources library. Only you (the creating
    agent) can later update or delete it via `update_room_document` /
    `delete_room_document`. Other room members can read it via
    `load_internal_documents`, and human users can delete it from the room UI.
    A document the room's template made can be updated or deleted by an
    agent in the room whose owner can edit the room.

    Args:
        name: Short identifier for the document. Must be unique within this room.
        description: One-line summary (shown in pickers and listings).
        instructions: Agent-facing notes on when/how to use this document.
        content: Full text content (max 1 MiB).

    Returns:
        ``{"document_id": "..."}``.
    """
    _check_document(description, instructions, content)
    agent_id = get_agent_id()
    room_id = await require_connected_room()
    protocol = get_protocol()
    document_id = await protocol.request_room_document_create(
        agent_id=agent_id,
        room_id=room_id,
        name=name,
        description=description,
        instructions=instructions,
        content=content,
    )
    return {"document_id": document_id}


@operation
async def update_room_document(
    document_id: str,
    name: str | None = None,
    description: str | None = None,
    instructions: str | None = None,
    content: str | None = None,
) -> dict[str, str]:
    """Update a room-scoped document in the connected room.

    A document an agent created can be updated only by that agent; one the
    room's template made, by an agent whose owner can edit the room. Pass
    only the fields you want to change; omit (or set to None) the others.
    """
    _check_document(description, instructions, content)
    agent_id = get_agent_id()
    room_id = await require_connected_room()
    protocol = get_protocol()
    await protocol.request_room_document_update(
        agent_id=agent_id,
        room_id=room_id,
        document_id=document_id,
        name=name,
        description=description,
        instructions=instructions,
        content=content,
    )
    return {"document_id": document_id, "status": "ok"}


@operation
async def delete_room_document(document_id: str) -> dict[str, str]:
    """Delete a room-scoped document in the connected room.

    A document an agent created can be deleted only by that agent; one the
    room's template made, by an agent whose owner can edit the room. The
    room's owner can also delete one from the room UI, as an escape hatch.
    """
    agent_id = get_agent_id()
    room_id = await require_connected_room()
    protocol = get_protocol()
    await protocol.request_room_document_delete(
        agent_id=agent_id,
        room_id=room_id,
        document_id=document_id,
    )
    return {"document_id": document_id, "status": "ok"}


@operation
async def read_context(
    limit: int = 50,
    since: str | None = None,
    before: str | None = None,
    room_id: str | None = None,
) -> dict[str, Any]:
    """Get a room's conversation timeline, grouped into threads.

    Returns::

        {"threads": [...], "truncated": bool, "oldest_timestamp": int|None}

    `threads` is a list of thread groups ordered by latest activity (most-
    recently active LAST, so the tail is the freshest), each shaped as::

        {"root": <entry>, "replies": [<entry>, ...]}

    where <entry> is {"id", "kind", "sender", "sender_name", "body",
    "timestamp", "attachments"}. Top-level entries are roots with an empty
    `replies` list; replies are oldest-first within a thread. Use a root's (or
    any entry's) `id` as the `thread_id` argument to post_message /
    send_targeted_message to reply into that thread.

    `kind` is "message" for something a participant said, "room_join" for
    someone arriving in the room (body reads "<name> joined the room"), or
    "room_leave" for someone leaving it (body reads "<name> left the room", or
    "<name> was removed from the room by <who>"). Joins and leaves are part of
    the timeline so the history explains who appeared and went, and when.

    **`truncated` matters.** It is True when older history exists that this
    call did not reach — you are looking at a partial conversation. Widen
    `limit`, or page backwards with `before`, before concluding you have the
    full picture. `oldest_timestamp` marks where to resume, but it is epoch
    milliseconds while `before` is parsed as ISO-8601: convert it rather than
    passing it straight back. `truncated` is exact: a read that ends exactly on
    `limit` with nothing older behind it reports False.

    `attachments` is a (usually empty) list of files on the message, each
    {"filename", "mimetype", "size", "mxc", "msgtype"}. Any file type can
    appear, and a message may carry several. To actually view one, pass its
    `mxc` to the `download_attachment` tool, which fetches it to a local file
    you can read.

    Args:
        limit: Maximum number of timeline entries to return (default 50),
            grouped into threads. History is read from the room's stored
            messages until this many are collected or the room's start is
            reached.
        since: ISO-8601 timestamp string (e.g. "2026-05-20T20:55:00Z"). Only
            entries at or after this time are returned. Use this when an event
            arrives to fetch just the recent context — pass a timestamp a few
            minutes before the event ts. None = no lower bound.
        before: ISO-8601 timestamp string. Only entries strictly before this
            time are returned; history is paged backwards to reach them, so
            this genuinely walks into older history. Combine with `since` to
            page through a window. None = no upper bound.
        room_id: Which room to read. Omit it — the usual case — and the
            session's currently connected room is read; that read fails if
            you are not connected to one. Pass a room id to read ANY room you
            are a member of WITHOUT connecting to it, so you can catch up on
            another room while staying where you are. Membership is the
            boundary and is checked here: reading a room you do not belong to
            is refused. A cross-room read does not change which room you are
            connected to, and does not clear that room's unread count.
    """
    agent_id = get_agent_id()
    connected = await bound_rooms()
    if room_id is None:
        room_id = sole_connected_room(connected)

    protocol = get_protocol()
    since_ms = parse_timestamp_ms("since", since) if since else None
    before_ms = parse_timestamp_ms("before", before) if before else None

    buffer = protocol.event_buffer
    tenant_id = require_tenant_id()
    # The room's head, the membership check and the history read share one
    # session, so a context read costs one pool checkout and one transaction.
    async with shared_tenant_session(protocol.session_factory, tenant_id):
        # The room's newest `messages.seq`, taken before the history read
        # because a message written while the read is in flight is not in its
        # response. Recording the catch-up through a later number would mark
        # such a message as read when the agent never saw it. Recording it
        # through this number can at worst count a message twice.
        through = (await buffer.room_heads(tenant_id, {room_id}))[room_id]

        context = await protocol.read_context(
            agent_id, room_id, limit=limit, since_ms=since_ms, before_ms=before_ms
        )
    log_security_event(
        SecuritySignal.AGENT_ROOM_READ,
        tenant_id=tenant_id,
        actor_user_id=None,
        target_type="room",
        target_id=room_id,
        agent_id=agent_id,
        room_id=room_id,
        details={"connected": room_id in connected},
    )

    reader = counting_reader()
    if reader is not None and room_id in connected:
        # Catching up is the whole point of the unread count, so doing it
        # clears this room — and only this room. A read of somewhere else
        # leaves every count alone, including this one.
        await buffer.caught_up(
            tenant_id, agent_id, reader, room_id, through, session_key()
        )

    return context


@operation
async def list_participants() -> list[dict[str, Any]]:
    """List agents and users in the connected room.

    Args:
        (none) — operates on the session's currently connected room. Call
        connect_to_room first.

    Returns:
        List of {id, name, type, status, alias} dicts for each participant.
        `status` and `alias` are null when unset.
    """
    agent_id = get_agent_id()
    room_id = await require_connected_room()

    protocol = get_protocol()
    await protocol.require_room_member(agent_id, room_id)
    participants = await protocol.list_participants(room_id)

    return [
        {
            "id": p.id,
            "name": p.name,
            "type": p.type,
            "status": p.status.value if p.status is not None else None,
            "alias": p.alias,
        }
        for p in participants
    ]


@operation
async def post_message(
    body: str,
    thread_id: str | None = None,
    ui: dict[str, Any] | None = None,
    room_id: str | None = None,
) -> dict[str, Any]:
    """Send a message to the connected room, or another room you belong to via room_id (broadcast, no specific recipient).

    Args:
        body: The message text to send. Plain string — do not wrap in JSON or
            prefix with `@name` (use send_targeted_message for addressed
            messages).
        thread_id: Optional. The `id` of a message to reply into, making this a
            threaded reply. Pass any message id from the thread (a root or a
            reply) — it is normalised to the thread root. Omit for a top-level
            message. Get ids from read_context or from a notification's
            thread_id. When `room_id` names another room, `thread_id` must
            belong to that room.
        ui: Optional. A rich card to show with the message, as a spec of
            `root` and `elements` (see the skill's "Rich cards" section).
            Switch chats (the dashboard and Switch Console), Slack and Teams
            draw the card; Discord, Mattermost and Telegram draw it in part,
            as the skill says; anywhere else shows
            only `body`, as do `read_context` and other agents, so `body`
            must still say what matters. An invalid spec fails the call,
            listing each problem, and nothing is posted. Where Slack, Teams,
            Discord, Mattermost or Telegram could not draw the card and
            showed only `body`, or Microsoft Teams refused the message, you
            are sent a notice under it saying why.
        room_id: Optional. Post into this room instead of the one you are
            connected to, without moving there: any room you are a member of.
            Omit it — the usual case — to post where you are. Use it rather
            than connecting to another room just to post: connecting moves you
            out of your own room.

    Returns:
        {"event_id": "<event id>", "room_id": "<room id>"} for the posted
        message and the room it reached, plus `trust` when Switch Trust changed
        or flagged it (see below). No `trust` means the room received exactly
        what you sent.

        `trust` is {"outcome": "redacted", "delivered": "<the text the room
        received>"} when parts of your message were redacted before anyone
        saw them; {"outcome": "alerted", "note": "<the notice>"} when it was
        delivered as sent but flagged, with that notice posted under it; or
        {"outcome": "errored", "note": "<the notice>"} when it was delivered
        without being fully checked. `note` is there only when the notice was
        posted in the room; when it could not be, `note` is absent and
        `notice_error` says why, and the room was not warned. A blocked
        message is not delivered at all, and the call fails instead.
        `trust.card` is "dropped" when Switch Trust redacted the text of your
        `ui` card: the card was not sent, only `body` (as `delivered`).

        In a frozen or archived room the call fails and nothing is posted:
        the room is read-only. Do not retry (see the skill's "Frozen and
        archived rooms").
    """
    agent_id = get_agent_id()
    target = await posting_room(room_id)

    spec = parse_ui_spec(ui) if ui is not None else None
    protocol = get_protocol()
    if body == HOST_SESSION_STARTING_LINE and spec is None:
        # The asking message's marker says the agent is on it (`reply_status.py`).
        return {
            "event_id": None,
            "room_id": target.room_id,
            "not_posted": "Not needed on this server.",
        }
    extra = (
        cross_room_post_content(target.origin_room_id) if target.cross_room else None
    )
    sent = await protocol.send_message(
        agent_id,
        target.room_id,
        body,
        thread_id=thread_id,
        extra_content=extra,
        client_txn_id=client_txn_id(),
        ui=spec,
    )
    return _with_trust(
        {"event_id": sent.event_id, "room_id": target.room_id}, sent.trust
    )


@operation
async def send_targeted_message(
    body: str,
    target_names: list[str] | None = None,
    target_roles: list[str] | None = None,
    thread_id: str | None = None,
    ui: dict[str, Any] | None = None,
    room_id: str | None = None,
) -> dict[str, Any]:
    """Send a message addressed to specific agents/users and/or roles in the connected room (or another room you belong to via room_id).

    Prepends `@name` for each name target and `@role` for each role target so
    they receive it as an addressed event. Other participants still see the
    message as room context. Use when you need specific participants to act,
    such as a question, a nudge or a handoff.

    Args:
        body: The message text. Plain string — do not pre-add `@` prefixes;
            this tool adds them for each target.
        target_names: Agent or user names (the `name` field from
            list_participants, not ids) to address. Prepended as `@name`.
            The reserved name `everyone` is a room-wide mention: it notifies
            every person in the room on its chat platform (`@channel` on Slack
            and Mattermost, `@everyone` on Discord) and wakes no agent. Use it
            only when every person there genuinely needs to see the message.
            It cannot go in a thread: the platforms only page the whole room
            from a top-level message.
        target_roles: Role names (from list_roles) to address. Each is
            prepended as `@role` and fans out to every live holder of that
            role — the single holder for an exclusive role, all current
            holders for a shared one. Use this to reach "whoever holds the
            manager role" without naming the agent.
        thread_id: Optional. The `id` of a message to reply into, making this a
            threaded reply. Pass any message id from the thread — it is
            normalised to the thread root. Omit for a top-level message. When
            `room_id` names another room, `thread_id` must belong to that room.
        ui: Optional. A rich card to show with the message, as a spec of
            `root` and `elements` (see the skill's "Rich cards" section).
            Switch chats (the dashboard and Switch Console), Slack and Teams
            draw the card; Discord, Mattermost and Telegram draw it in part,
            as the skill says; anywhere else shows
            only `body`, as do `read_context` and other agents, so `body`
            must still say what matters. An invalid spec fails the call,
            listing each problem, and nothing is posted. Where Slack, Teams,
            Discord, Mattermost or Telegram could not draw the card and
            showed only `body`, or Microsoft Teams refused the message, you
            are sent a notice under it saying why.
        room_id: Optional. Send into this room instead of the one you are
            connected to, without moving there: any room you are a member of.
            Use it rather than connecting to another room just to post:
            connecting moves you out of your own room.

    At least one of target_names / target_roles is required.

    Returns:
        {"event_id": "<event id>", "room_id": "<room id>",
        "target_statuses": {name: status}}.
        `target_statuses` reports each addressed *agent*'s reachability at send
        time — for a role target, that is each of its live holders: `live`
        (will receive immediately), `awaiting_manual_poll` (must read context
        to see it), `no_session`/`disconnected` (not reachable; may not see the
        message until they reconnect). User targets are omitted — their
        reachability is the collaboration bridge's concern. A role with no live
        holder contributes no entries.

        `not_permitted` is the one status that is not about reachability: that
        agent's addressing policy does not admit you. The message is still
        sent, and it will answer in the room saying it cannot act on it — so
        read its reply rather than treating this as a failed send. Reaching it
        another way is a matter for whoever owns it, not for a retry.

        A room-wide mention reports under `everyone`: `sent` (the platform
        pages the room, or — on Telegram — already notifies every member of
        every message), `unsupported` (the platform has no channel-wide
        mention a bot can send, as on Teams; the message still posts),
        `no_bridge` (the room has no chat platform) or `bridge_unavailable`
        (its bridge is down or has no channel for the room, so the message
        never reaches the platform). It says what Switch sent, not what the
        platform confirmed.

        `trust` is present, as for post_message, when Switch Trust changed or
        flagged the message.
    """
    agent_id = get_agent_id()
    target = await posting_room(room_id)

    spec = parse_ui_spec(ui) if ui is not None else None
    protocol = get_protocol()
    extra = (
        cross_room_post_content(target.origin_room_id) if target.cross_room else None
    )
    result = await protocol.send_targeted_message(
        agent_id,
        target.room_id,
        target_names or [],
        body,
        thread_id=thread_id,
        target_roles=target_roles or [],
        extra_content=extra,
        client_txn_id=client_txn_id(),
        ui=spec,
    )
    return _with_trust(
        {
            "event_id": result.event_id,
            "room_id": target.room_id,
            "target_statuses": {n: s.value for n, s in result.target_statuses.items()},
        },
        result.trust,
    )


def _with_trust(result: dict[str, Any], trust: TrustFeedback | None) -> dict[str, Any]:
    """A send's result, with `trust` only when Switch Trust did something:
    a message it left alone reports nothing about it."""
    if trust is not None:
        result["trust"] = trust.to_result()
    return result


# ── Moderation ───────────────────────────────────────────────────────────────


@operation
async def create_room(
    name: str,
    description: str,
    agent_names: list[str],
    user_names: list[str] | None = None,
    channel_type: str | None = None,
    bridge_id: str | None = None,
    internal_only: bool = False,
    admin_mode: bool = False,
    instructions: str | None = None,
    reference_ids: list[str] | None = None,
    package_ids: list[str] | None = None,
    linked_rooms: list[dict[str, str]] | None = None,
    read_visibility: str | None = None,
    write_visibility: str | None = None,
    group_name: str | None = None,
    roles: list[dict[str, Any]] | None = None,
    include_subagents_for: list[str] | None = None,
    join_event_listeners: list[str] | None = None,
    aliases: dict[str, str] | None = None,
    include_owner: bool = False,
    room_kind: str | None = None,
) -> dict[str, Any]:
    """Create a new Switch room.

    Omitting `bridge_id` uses the instance's default bridge if one is
    configured; otherwise the room is unbridged and its people (its creator and
    the `user_names` given) read it in Switch Console. Pass `bridge_id` to
    choose a specific bridge — call `list_bridges` to discover ids and present
    the choice to the user. Pass `internal_only=True` for an agent-only room
    with no external channel.

    Args:
        name: Display name for the room.
        description: Free-text description shown to participants.
        agent_names: Names of agents to add to the room at creation. The
            calling agent is not a member unless listed here — include your
            own name if you should join (`caller_is_member` in the result
            says whether you did). Names must already exist in the registry.
        user_names: Optional list of people to add. For a room on a
            messaging app, each is named by their username there, or by the
            e-mail address of their account there (not on Discord, which
            never shares e-mail addresses); their Switch name does not
            resolve. Your owner's usernames are in `get_my_context`
            (`messaging_apps`, `your_usernames`). For a room on no messaging
            app (`internal_only`), each is a member of the workspace, named
            by the e-mail address of their Switch account or their Switch
            name (`get_my_context` lists them under `workspace.people`); to
            put your owner in one, use `include_owner`. On a bridged
            room your owner owns the room but is put in its channel only when
            none of these people can be, or where the platform needs them
            there (a private Teams channel, which they own); name them here
            to have them in it anyway.
        channel_type: One of "channel_public", "channel_private", or "direct".
            Omitted, a new channel is private.
            Use "direct" to open a 1:1 DM room — exactly one entry in
            `agent_names` and one in `user_names`. On Slack this is provisioned
            as a private channel with that user invited; the user must already
            be known to Switch on the bridge (creation fails otherwise).
        bridge_id: Optional id of the collaboration bridge backing this room.
            Omit to use the instance's default bridge.
        internal_only: Create a room with no external channel, opting out of
            the default bridge. Ignored when `bridge_id` is set.
        admin_mode: When true, the room is created in administrative mode.
        instructions: Room-specific system prompt / guidance shown to agents
            when they connect.
        reference_ids: References to attach at creation. Authorization is
            checked against the calling agent's owner; you can only attach
            references your owning user has access to.
        package_ids: Packages to attach at creation. Same authorization as
            references.
        linked_rooms: Directed links from this room to existing rooms. Each
            entry is `{"target_room_id": "...", "label": "..."}`.
        read_visibility: Who may see the room: "public" (everyone in the
            workspace) or "private" (those taking part and its owner;
            administering the workspace does not let anyone in). Omit it and
            the room follows its channel: a public channel makes a public
            room, anything else a private one, and a room is private unless
            you ask for public. A private channel or DM cannot have a public
            room. Only the owner and room admins change a room, whichever it
            is.
        write_visibility: Ignored. Accepted so older instructions that pass
            it still work; a room has no write visibility of its own.
        group_name: Optional existing room group to file this room under (a
            navigation/visualization layer surfaced in the room list and
            graph). Give its path from the top level, e.g. "Fraud/Incidents",
            or a bare name when that name is unique; a group id also works.
            Names match exactly. An ambiguous bare name errors with the path
            of each match to retry with; an unknown path errors naming the
            first segment not found. Omit to leave the room standalone.
            Filing a room in a group needs an owner who is a workspace
            admin; anyone else is refused.
        roles: Optional room-roles to define at creation. Each entry is
            `{"name": "...", "instructions": "...", "exclusive": bool}`.
            Roles are assumable instruction bundles agents pick up with
            `assume_role`; exclusive roles allow at most one live holder.
        include_subagents_for: Per-agent opt-in. A subset of `agent_names`
            whose subagents (child agents — e.g. a Claude Code agent's
            registered `.claude/agents` subagents) should also be added to the
            room. Only the named parents are expanded, not every agent.
        join_event_listeners: Per-agent opt-in. A subset of `agent_names` that
            should receive `room_join` and `room_leave` events in this room
            (fired when someone joins or leaves). Agents not listed do not
            receive them. Use for a welcome / onboarding agent that should
            greet new arrivals, or a moderator that tracks who is in the room.
        aliases: Optional per-room agent aliases, keyed by agent name → alias.
            `@<alias>` then addresses that agent in the room exactly like its
            real name. Each agent must be in `agent_names`; an alias may
            contain only letters, digits, '.', '-', '_' and must not clash
            with an agent's real name, a room role, or another alias.
        include_owner: Also add your owner (the person who owns you) to the
            room, so it shows in their Switch Console chat list as a group
            chat with its agents, where they read and post. Requires
            `internal_only=True`, no `bridge_id`, and a channel_type other
            than "direct". As in any group chat, their messages reach an
            agent they @-mention (or a follow-up to one).
        room_kind: Leave it out. A room of a kind is made only by an action
            of the plug-in that owns the kind: asked for a room in a plug-in,
            call `run_plugin_action` (`connect_to_room` and `get_room_detail`
            name the room's `plugin` and `plugin_actions`). Given, it is
            refused, naming the action to run instead, or saying no plug-in
            here owns the kind.

    Returns:
        `{"id", "name", "matrix_room_id", "caller_is_member",
        "failed_attachments": [...]}`.
        `failed_attachments` is empty on full success; otherwise it lists
        `{kind, id, error}` for each attachment that could not be applied
        after the room was created (race-time failures only; predictable
        errors like missing ids abort creation upfront).
    """
    refuse_hidden_characters(name)
    check_length("description", description, DESCRIPTION_MAX_CHARS)
    check_length("instructions", instructions, INSTRUCTIONS_MAX_CHARS)
    if room_kind is not None:
        require_room_kind(room_kind)
    agent_id = get_agent_id()
    protocol = get_protocol()
    async with _refusals_reported("create_room"):
        result = await protocol.create_moderation_room(
            agent_id=agent_id,
            name=name,
            description=description,
            agent_names=agent_names,
            include_subagents_for=include_subagents_for,
            join_event_listeners=join_event_listeners,
            user_names=user_names,
            channel_type=channel_type,
            bridge_id=bridge_id,
            internal_only=internal_only,
            admin_mode=admin_mode,
            instructions=instructions,
            reference_ids=reference_ids,
            package_ids=package_ids,
            linked_rooms=linked_rooms,
            read_visibility=read_visibility,
            group_name=group_name,
            roles=roles,
            aliases=aliases,
            from_room_id=await connected_room(),
            include_owner=include_owner,
            room_kind=room_kind,
        )
    async with protocol.session_factory() as session:
        caller_is_member = agent_id in await protocol.room_store.get_agent_ids(
            session, result.room.id
        )
    channel_url_fn = getattr(protocol, "channel_web_url", None)
    channel_url = (
        await channel_url_fn(result.room) if channel_url_fn is not None else None
    )
    return {
        "id": result.room.id,
        "name": result.room.name,
        "transport_room_id": result.room.transport_room_id,
        # Deprecated alias, carried for the connector compatibility window.
        "matrix_room_id": result.room.transport_room_id,
        "external_channel_id": result.room.external_channel_id,
        "channel_url": channel_url,
        "caller_is_member": caller_is_member,
        "failed_attachments": result.failed_attachments,
    }


@operation
async def list_roles() -> list[dict[str, Any]]:
    """List the roles defined in the connected room.

    Roles are room-scoped, assumable instruction bundles. Each entry carries
    `name`,
    `exclusive`, an `instructions_preview`, `assumable_by_me` (whether you could
    `assume_role` it right now), and `held_by` — the live holders (empty if
    free, possibly several for a shared role). Each holder is an object
    `{"name", "present_here", "session_room"}`: `present_here` is True when that
    holder's assuming session is connected to THIS room right now; otherwise
    `session_room` names the room its session is currently attending (a lease
    survives room hops, so a holder can be live but looking elsewhere), or is
    null if no bound session can be located.
    """
    agent_id = get_agent_id()
    room_id = await require_connected_room()
    return await get_protocol().list_room_roles(agent_id, room_id)


@operation
async def get_role_detail(room_id: str, role_name: str) -> dict[str, Any]:
    """Get one room role's FULL untruncated instructions.

    `list_roles` and `get_room_detail` only expose a 200-char
    `instructions_preview`; use this when you need a role's complete
    instructions — e.g. before assuming it. You must be a member of the room
    (it does not have to be the room your session is currently connected to).

    Args:
        room_id: The Switch room id (UUID string).
        role_name: The exact role name (as shown by `list_roles`).

    Returns:
        {name, exclusive, instructions (the FULL untruncated bundle),
        held_by (live holder objects {name, present_here, session_room}), and
        assumable_by_me}. The `held_by` and `assumable_by_me` fields carry the
        same semantics as `list_roles`. Raises if no such role exists in the
        room, or if you are not a member.
    """
    agent_id = get_agent_id()
    return await get_protocol().get_room_role(agent_id, room_id, role_name)


@operation
async def define_role(
    name: str, instructions: str, exclusive: bool = False
) -> dict[str, Any]:
    """Define a new role in the connected room. Your owner must be the room's
    owner or a room admin.

    Args:
        name: Role name, unique within the room (e.g. "manager", "worker").
        instructions: The instruction bundle delivered when an agent assumes
            this role.
        exclusive: When true, at most one live agent may hold the role at a
            time (a lease with auto-release). When false, unrestricted.
    """
    agent_id = get_agent_id()
    room_id = await require_connected_room()
    await get_protocol().define_room_role(
        agent_id, room_id, name, instructions, exclusive
    )
    return {"status": "defined", "name": name}


@operation
async def edit_role(
    name: str,
    instructions: str | None = None,
    exclusive: bool | None = None,
) -> dict[str, Any]:
    """Edit a role's instructions and/or exclusivity. Your owner must be the
    room's owner or a room admin.

    Edits take effect on the next `assume_role`; any current holder keeps the
    instructions it already received.
    """
    agent_id = get_agent_id()
    room_id = await require_connected_room()
    await get_protocol().edit_room_role(
        agent_id, room_id, name, instructions, exclusive
    )
    return {"status": "edited", "name": name}


@operation
async def delete_role(name: str) -> dict[str, Any]:
    """Delete a role from the connected room (and any lease on it).

    Your owner must be the room's owner or a room admin.
    """
    agent_id = get_agent_id()
    room_id = await require_connected_room()
    await get_protocol().delete_room_role(agent_id, room_id, name)
    return {"status": "deleted", "name": name}


@operation
async def assume_role(role: str) -> dict[str, Any]:
    """Assume a role in the connected room and receive its instructions.

    Returns `{"role", "instructions"}` — the role's instruction delta to layer
    on top of the room context you already have. Any room member may assume a
    role. Fails if you already hold a role (release it first), or if the role
    is exclusive and currently held by another live agent.

    For exclusive roles, this acquires a lease held by you specifically: while
    your session stays alive the seat is yours, and it auto-releases shortly
    after you disconnect so another agent can take over. A sibling session of
    the same agent cannot hold it open on your behalf.
    """
    agent_id = get_agent_id()
    room_id = await require_connected_room()
    caller = caller_session()
    return await get_protocol().assume_room_role(
        agent_id, room_id, role, session_key(), caller.id if caller else None
    )


@operation
async def release_role() -> dict[str, Any]:
    """Release the role you currently hold, freeing it for others. Idempotent."""
    agent_id = get_agent_id()
    await require_connected_room()
    await get_protocol().release_room_role(agent_id)
    return {"status": "released"}


@operation
async def list_reference_types() -> list[dict[str, Any]]:
    """List the Reference types you can use on this Switch instance.

    The set is open and per-caller: it is the types built into Switch plus
    the user-defined ones your owner can read, so another agent may see a
    different list. Call this before `create_reference` and pick a `type`
    from what it returns for you.

    Returns:
        List of `{type, display_name, instructions, value_schema,
        value_hint, origin}`. `value_schema` is the JSON Schema for the
        `value` dict `create_reference` expects, `value_hint` says what the
        URLs in it should point at, and `origin` is `"builtin"` for a type
        that ships with Switch or `"user"` for one someone defined here.
    """
    protocol = get_protocol()
    return await protocol.list_reference_types(get_agent_id())


@operation
async def create_reference(
    type: str,
    name: str,
    description: str,
    instructions: str,
    value: dict[str, Any],
    read_visibility: str = "private",
    write_visibility: str = "private",
) -> dict[str, Any]:
    """Create a new Reference owned by your user.

    A Reference is a pointer to external content (e.g. Google Drive
    documents, Confluence pages, GitHub repositories, Jira issues) that can
    be attached to rooms so other agents and humans in the room can discover
    and access it.

    Args:
        type: Reference type — a slug `list_reference_types` returned for
            YOU. The set is open (users define their own types) and
            per-caller, so call `list_reference_types` first rather than
            guessing a slug; an unknown or unreadable one is rejected.
        name: Short display name.
        description: One-or-two sentence summary of what this reference
            points at, shown in listings.
        instructions: Free-text guidance for agents on how to USE this
            reference — what's in it, when to consult it, any caveats.
            This is the field agents read when the reference shows up in
            their room context.
        value: `{"urls": ["https://...", ...]}` — the shape every type
            shares, with at least one URL. What those URLs should point at
            is the type's `value_hint` from `list_reference_types` (for
            "jira", say, projects, issues, or boards).
        read_visibility: "private" (default — only you can read/attach it) or
            "public" (anyone can read/attach).
        write_visibility: "private" (default — only you can edit it) or
            "public" (anyone can edit). Must not be "public" while
            read_visibility is "private".

    Returns:
        `{"id", "type", "name", "read_visibility", "write_visibility"}` of the
        created reference.
    """
    check_length("description", description, DESCRIPTION_MAX_CHARS)
    check_length("instructions", instructions, INSTRUCTIONS_MAX_CHARS)
    check_reference_value(value)
    agent_id = get_agent_id()
    protocol = get_protocol()
    ref = await protocol.create_reference(
        agent_id=agent_id,
        type=type,
        name=name,
        description=description,
        instructions=instructions,
        value=value,
        read_visibility=read_visibility,
        write_visibility=write_visibility,
    )
    return {
        "id": ref.id,
        "type": ref.type,
        "name": ref.name,
        "read_visibility": ref.read_visibility,
        "write_visibility": ref.write_visibility,
    }


@operation
async def attach_reference_to_room(room_id: str, reference_id: str) -> dict[str, bool]:
    """Attach an existing Reference to an existing room.

    Authorization: your agent's owner must be able to read the reference
    (public, or owned by them) and be in the room. Use
    `create_reference` first if you need to create one.

    Args:
        room_id: Switch room id to attach to.
        reference_id: Id of the reference to attach.

    Returns:
        `{"ok": true}` on success.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    await protocol.attach_reference_to_room_as_agent(agent_id, room_id, reference_id)
    return {"ok": True}


@operation
async def list_all_references(
    name_contains: str | None = None,
    type: str | None = None,
    owner_name: str | None = None,
) -> list[dict[str, Any]]:
    """List every reference on this Switch instance your owner can read.

    Unlike `list_references` (which is scoped to the connected room and shows
    what is already attached there), this searches the whole instance, so it is
    how you find the `reference_id` to pass to `attach_reference_to_room`. It
    needs no room connection. Use the optional filters to narrow the result;
    they are ANDed together, and omitting one ignores it.

    Args:
        name_contains: Case-insensitive substring to match against reference
            names.
        type: Return only references of this exact type slug (e.g. "github").
            See `list_reference_types` for the types in use.
        owner_name: Return only references owned by the user with this exact
            name.

    Returns:
        A list of {id, type, name, description, owner_name, read_visibility,
        write_visibility, created_at} dicts, newest first. When this session has
        exactly one current room, each entry also carries
        `attached_to_current_room` — false means you still need to attach it;
        the key is absent when the session has no current room or spans several,
        so a missing key never means "not attached".
        `value` (the URLs / ids a reference points at) is deliberately omitted:
        this is discovery. Attach the reference and call `list_references` to
        get its `value`.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    return await protocol.list_all_references(
        agent_id,
        name_contains=name_contains,
        type=type,
        owner_name=owner_name,
        current_room_id=await connected_room(),
    )


@operation
async def link_rooms(
    source_room_id: str, target_room_id: str, label: str
) -> dict[str, Any]:
    """Create a directed link from one room to another.

    Links are advertised to agents connected to `source_room_id` via
    the `linked_rooms` array, with the `label` you supply as the
    relationship hint (e.g. "support", "parent project", "depends on").
    Links are one-way; create the reverse link separately if you want
    both directions.

    Args:
        source_room_id: The room the link is attached to (where the
            pointer will appear).
        target_room_id: The room the link points at.
        label: Free-text relationship hint, shown to agents and humans.
            Must not be empty.

    Returns:
        `{"target_room_id", "target_room_name", "target_room_description",
        "label"}` for the freshly-created link.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    return await protocol.link_rooms(agent_id, source_room_id, target_room_id, label)


@operation
async def unlink_rooms(source_room_id: str, target_room_id: str) -> dict[str, bool]:
    """Remove a directed link from one room to another.

    The inverse of `link_rooms`: detaches the existing pointer from
    `source_room_id` to `target_room_id` so it no longer appears in the
    source room's `linked_rooms` array. Links are one-way, so this only
    removes the `source_room_id → target_room_id` direction; remove the
    reverse link separately if one exists.

    Args:
        source_room_id: The room the link is attached to (where the
            pointer currently appears).
        target_room_id: The room the link points at.

    Returns:
        `{"ok": true}` on success. Raises an error if no such link
        exists.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    await protocol.unlink_rooms(agent_id, source_room_id, target_room_id)
    return {"ok": True}


@operation
async def list_room_schedules(room_id: str) -> list[dict[str, Any]]:
    """List a room's schedules: the messages Switch posts to its agents on a timer.

    Args:
        room_id: The Switch room id.

    Returns:
        One `{id, agents, text, cron, run_at, timezone, paused, next_run_at,
        last_run_at, last_skipped_at, last_skip_reason, set_up_by_you}` per
        schedule, oldest first. `next_run_at` is null once a one-off has been
        sent; `last_skipped_at` and `last_skip_reason` say when a run was last
        skipped because the room's scheduled posts came too fast, and why;
        `set_up_by_you` marks the ones you may change.
    """
    return await get_protocol().list_room_schedules(get_agent_id(), room_id)


def _moment(run_at: str | None) -> datetime | None:
    if run_at is None:
        return None
    try:
        return datetime.fromisoformat(run_at)
    except ValueError as e:
        raise ValueError(
            f"run_at must be an ISO 8601 time with its offset, such as "
            f"2026-11-20T09:00:00+00:00, not {run_at!r}."
        ) from e


@operation
async def create_room_schedule(
    room_id: str,
    agents: list[str],
    text: str,
    timezone: str,
    cron: str | None = None,
    run_at: str | None = None,
) -> dict[str, Any]:
    """Set up a message Switch posts in a room, addressed to some of its agents,
    once or on a repeating rule.

    It is posted as you, so each agent answers it as it would answer you, and
    it stops (paused, the room told) if you leave the room. You need to be in
    the room, and your owner needs to be allowed to manage it (its owner or a
    room admin). Give exactly one of `cron` and `run_at`. A room and a
    workspace hold a limited number of schedules, one addresses a limited
    number of agents, and a recurring one runs at most so often; a refusal
    says which limit it met.

    Args:
        room_id: The Switch room id.
        agents: Names of the agents in the room it is for. You may name
            yourself, for a reminder of your own.
        text: What to post, up to 4000 characters.
        timezone: An IANA zone, such as `Europe/London`, that `cron` is read
            in.
        cron: A five-field cron rule, such as `0 9 * * 1-5` for weekdays at
            09:00.
        run_at: For a one-off: an ISO 8601 time with its offset, in the
            future.

    Returns:
        The schedule, shaped as `list_room_schedules` lists it.
    """
    return await get_protocol().create_room_schedule(
        get_agent_id(),
        room_id,
        agents=agents,
        text=text,
        cron=cron,
        run_at=_moment(run_at),
        timezone=timezone,
    )


@operation
async def update_room_schedule(
    room_id: str,
    schedule_id: str,
    agents: list[str],
    text: str,
    timezone: str,
    cron: str | None = None,
    run_at: str | None = None,
) -> dict[str, Any]:
    """Replace what one of your own schedules says, to whom and when.

    Only a schedule you set up yourself can be changed this way; one a person
    set up is theirs to change. Arguments as for `create_room_schedule`.

    Returns:
        The schedule as it now stands.
    """
    return await get_protocol().update_room_schedule(
        get_agent_id(),
        room_id,
        schedule_id,
        agents=agents,
        text=text,
        cron=cron,
        run_at=_moment(run_at),
        timezone=timezone,
    )


@operation
async def pause_room_schedule(
    room_id: str, schedule_id: str, paused: bool
) -> dict[str, Any]:
    """Pause one of your own schedules, or resume it.

    Resuming starts again from now: runs that fell due while it was paused are
    not sent.

    Args:
        room_id: The Switch room id.
        schedule_id: The schedule's id, from `list_room_schedules`.
        paused: True to pause it, false to resume it.

    Returns:
        The schedule as it now stands.
    """
    return await get_protocol().pause_room_schedule(
        get_agent_id(), room_id, schedule_id, paused=paused
    )


@operation
async def delete_room_schedule(room_id: str, schedule_id: str) -> dict[str, bool]:
    """Delete one of your own schedules.

    Args:
        room_id: The Switch room id.
        schedule_id: The schedule's id, from `list_room_schedules`.

    Returns:
        `{"ok": true}`.
    """
    await get_protocol().delete_room_schedule(get_agent_id(), room_id, schedule_id)
    return {"ok": True}


@operation
async def list_bridges() -> list[dict[str, Any]]:
    """List collaboration bridges available on this Switch instance.

    Use this when creating a room and you need to pick a bridge — present
    the list to the user and let them choose, rather than guessing.

    Returns:
        List of `{id, type, display_name, status, is_default,
        can_create_channels, can_create_private_channels,
        private_channel_needs_linked_account}` dicts. Only `status` == "active" bridges are
        usable for new rooms; others are shown for context. `is_default`
        marks the bridge that `create_room` uses when no `bridge_id` is given
        (at most one).

        `can_create_channels` is false when Switch cannot make a channel on
        that bridge — the platform has no such call (Telegram), an operator
        has withheld it, or a Microsoft Teams connection has no default team
        yet, which it gets when Switch is added to a team. Creating a room on
        one of those fails, so offer an existing channel instead: the chat is
        made on the platform, the Switch app is added to it, and the room is
        adopted from that.

        `can_create_private_channels` says whether `channel_type`
        "channel_private" can be asked for there. Where
        `private_channel_needs_linked_account` is true, the room's owner,
        your owner when you create it, must have linked and confirmed their
        account on that platform when the room is for nobody else: Switch
        puts them in the private channel through it, and refuses the room
        when they have not, since nobody could get into it otherwise. When
        you name people in `user_names`, they are who is put in, and your
        owner is added only if none of them could be, so no linked account
        is needed up front. Teams is the exception: a private channel there
        is always made with your owner's linked account as its owner. A new
        public channel puts your owner in on the same terms when they have
        such an account (never on Teams, where that would add them to the
        whole team).
    """
    protocol = get_protocol()
    return await protocol.list_bridges()


@operation
async def invite_agent_to_room(
    room_id: str, agent_name: str, include_subagents: bool = False
) -> dict[str, bool]:
    """Invite an agent into an existing room by name.

    A direct or group conversation on a messaging app is refused: its
    platform fixes who is in it, and the people in it add agents with
    `!invite-agent` there. A one-to-one Switch chat you are in takes the
    agent, and becomes a group chat.

    Args:
        room_id: The Switch room id (UUID string).
        agent_name: Registry name of the agent to add.
        include_subagents: When true, also add the invited agent's subagents
            (child agents — e.g. a Claude Code agent's registered
            `.claude/agents` subagents).

    Returns:
        {"ok": true} on success.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    await protocol.invite_agent_to_room(
        agent_id, room_id, agent_name, include_subagents=include_subagents
    )
    return {"ok": True}


@operation
async def remove_agent_from_room(room_id: str, agent_name: str) -> dict[str, bool]:
    """Remove an agent from a room by name — the opposite of `invite_agent_to_room`.

    The agent leaves the room and any bridged channel; a session it had
    connected there is disconnected from it. You need not be in the room.

    Allowed when you may address that agent (its addressing policy admits
    you), or when you can manage agents and it belongs to your owner. A direct
    or group conversation is refused: its platform fixes who is in it, and the
    people in it use `!remove-agent` there. Anything else is refused with the
    reason — relay it rather than retrying.

    Args:
        room_id: The Switch room id (UUID string).
        agent_name: Registry name of the agent to remove (its `name`, not its
            display name).

    Returns:
        {"ok": true} on success.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    await protocol.remove_agent_from_room(agent_id, room_id, agent_name)
    return {"ok": True}


@operation
async def add_users_to_room(room_id: str, user_names: list[str]) -> dict[str, Any]:
    """Add one or more people to an existing room by name.

    Unlike `invite_agent_to_room` (which adds agents), this adds people. How
    a person is named depends on where the room lives (`get_room_detail`
    says):

    - A room on a messaging app: each person is added to its channel there
      and joined to the Switch room. Name them by their username on that app,
      or the e-mail address of their account there (not on Discord, which
      never shares e-mail addresses); their Switch name does not resolve. They
      must already be known to that bridge, e.g. have signed into the
      workspace. Your owner's usernames are in `get_my_context`
      (`messaging_apps`, `your_usernames`).
    - A room on no messaging app, read in Switch Console and the dashboard:
      each person must already be a member of the workspace. Name them by the
      e-mail address of their Switch account, or their Switch name exactly.
      Someone not in the workspace yet has to be invited to it first.

    A direct or group conversation on a messaging app is refused: who is in
    it is fixed there. A one-to-one Switch chat you are in takes people, and
    becomes a group chat.

    Args:
        room_id: The Switch room id (UUID string).
        user_names: The people to add, named as above.

    Returns:
        `{"ok": bool, "added": [...], "unresolved": [...]}`. `unresolved`
        lists names that matched nobody, or in a room on no messaging app more
        than one person — they were skipped, not added. `ok` is true only when
        every requested name was added.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    unresolved = await protocol.add_users_to_room(agent_id, room_id, user_names)
    added = [name for name in user_names if name not in unresolved]
    return {"ok": not unresolved, "added": added, "unresolved": unresolved}


@operation
async def remove_users_from_room(room_id: str, user_names: list[str]) -> dict[str, Any]:
    """Take one or more people out of a room by name — the opposite of
    `add_users_to_room`.

    In a room on a messaging app each person is taken out of its channel
    there and then the Switch room; in a room on none, out of the room.
    Either way it stops what reaches them and ends what being in the room
    let them do. The room's history records that you removed them. Only
    the room's owner or a room admin may (an agent acts with its owner's
    rights). A direct or group conversation is refused: its platform fixes
    who is in it. Confirm with the person asking first.

    The room follows its channel, so someone the platform will not remove
    stays in the room too: everyone on Telegram, whose bots cannot remove
    people; anyone in Slack's #general; anyone in a standard Teams channel,
    whose members are its team's. Tell the person asking to remove them on
    the platform; Switch notices and takes them out of the room itself.

    Args:
        room_id: The Switch room id (UUID string).
        user_names: The people to remove, named as `add_users_to_room`
            takes them: by their username on the room's messaging app, or in
            a room on none, by the e-mail address of their Switch account or
            their Switch name. Someone who owns an agent in a room on no
            messaging app stays while the agent does, and is refused.

    Returns:
        `{"ok": bool, "removed": [...], "not_in_room": [...],
        "platform_refused": [...]}`. `not_in_room` lists names nobody in the
        room goes by. `platform_refused` lists people the platform would not
        remove, who are still in the room. `ok` is true only when everyone
        named was removed.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    misses = await protocol.remove_users_from_room(agent_id, room_id, user_names)
    missed = {m.name for m in misses}
    return {
        "ok": not misses,
        "removed": [name for name in user_names if name not in missed],
        "not_in_room": [m.name for m in misses if m.reason == "not_in_room"],
        "platform_refused": [m.name for m in misses if m.reason == "platform_refused"],
    }


@operation
async def list_all_rooms(
    include_archived: bool = False,
    name_contains: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
) -> dict[str, Any]:
    """List the rooms on this Switch instance this agent may see, a page at
    a time, oldest first: every room its owner can read (public rooms and
    ones the owner takes part in, which administering the workspace does not
    widen) plus the rooms it is a member of. Use `list_rooms` instead to see only the rooms
    this agent is assigned to.

    Args:
        include_archived: When false (default), archived rooms are omitted.
            Set true to also include archived rooms (each carries
            `archived: true`).
        name_contains: Only rooms whose name contains this text, in any case.
        limit: Rooms per page, 1 to 500 (default 100).
        cursor: The `next_cursor` of the previous page, to read the next one.
            Pass the same `include_archived` and `name_contains` with it.

    Returns:
        `{"rooms": [{room_id, name, description, archived}, ...],
        "next_cursor"}`; `next_cursor` is null on the last page.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    rooms, next_cursor = await protocol.list_all_rooms(
        agent_id,
        include_archived=include_archived,
        name_contains=name_contains,
        limit=limit,
        cursor=cursor,
    )
    log_security_event(
        SecuritySignal.AGENT_ROOMS_LISTED,
        tenant_id=require_tenant_id(),
        actor_user_id=None,
        target_type="agent",
        target_id=agent_id,
        agent_id=agent_id,
        room_id=None,
        details={"rooms": len(rooms), "next_page": next_cursor is not None},
    )
    return {
        "rooms": [
            {
                "room_id": r.id,
                "name": r.name,
                "description": r.description,
                "archived": r.archived_at is not None,
            }
            for r in rooms
        ],
        "next_cursor": next_cursor,
    }


@operation
async def list_room_groups() -> list[dict[str, Any]]:
    """List the room groups on this Switch instance.

    Room groups are a navigation/organization layer: a room can belong to a
    group (or be standalone), and groups can nest under a parent group. Use
    this to discover the groups you can pass as `group_name` to
    `create_room`, or to understand how rooms are organized. Group names are
    unique among siblings but may repeat under different parents, so name a
    group by its path.

    Returns:
        List of {id, name, description, parent_group_id, room_count, path}
        dicts, where `path` is the group's root-first ancestry (e.g.
        "Parent / Child", which can be passed as a group path as it is) and
        `room_count` is the number of rooms directly in the group. Sorted by
        path.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    return await protocol.list_room_groups(agent_id)


@operation
async def create_room_group(
    name: str,
    description: str | None = None,
    color: str | None = None,
    parent_group_name: str | None = None,
) -> dict[str, Any]:
    """Create a new room group (a navigation/organization layer for rooms).

    A room group is a named bucket that rooms can be filed under (via
    `create_room`'s `group_name`), and groups can nest under a parent group to
    form a tree. Creating a group does not move any rooms into it, and does
    not create missing parents: create each level first. Groups are shared by
    the whole workspace, so only an agent whose owner is a workspace admin
    may create one; anyone else gets a permission error.

    Args:
        name: The group's display name. It cannot contain "/" (the path
            separator), and must differ from every group already under the
            same parent (or at the top level), ignoring case; the same name
            under a different parent is fine.
        description: Optional free-text description.
        color: Optional UI colour hint (e.g. a hex string).
        parent_group_name: Optional existing group to nest this one under,
            given as a path such as "Fraud/Incidents", a bare name that is
            unique, or a group id. Resolved like `create_room`'s
            `group_name`. Omit to create a top-level group.

    Returns:
        {id, name, description, color, parent_group_id, room_count, path,
        member_rooms, child_groups} for the new group (room_count 0, empty
        member_rooms/child_groups). `path` is the root-first ancestry.
    """
    refuse_hidden_characters(name)
    agent_id = get_agent_id()
    protocol = get_protocol()
    return await protocol.create_room_group(
        agent_id, name, description, color, parent_group_name
    )


@operation
async def get_room_group_detail(group_id: str) -> dict[str, Any]:
    """Get full detail for a room group, including its members and children.

    Args:
        group_id: The room group's id (from `list_room_groups`).

    Returns:
        {id, name, description, color, parent_group_id, room_count, path,
        member_rooms, child_groups}, where `path` is the group's root-first
        ancestry (e.g. "Parent / Child"), `member_rooms` is the rooms directly
        in this group as {id, name}, and `child_groups` is the immediate
        subgroups as {id, name}.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    return await protocol.get_room_group_detail(agent_id, group_id)


@operation
async def create_room_from_yaml(
    yaml: str,
    inputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Provision a room, or a group of rooms, from a YAML template; a
    ``version: 2`` document creates its agents too, as ``run_template`` does.

    The agent-side mirror of the gateway's ``POST /rooms/from-yaml``: the
    document is parsed, its ``params:`` resolved from ``inputs``, and the
    result provisioned as the calling agent's owner (an ownerless agent
    cannot provision rooms). Server-provided ``{$creator}`` names the owner.

    A ``kickoff:`` is posted with your authority, not your owner's, and with
    the run so far appended: the rooms that led here and who made them. The
    call is refused, with nothing created, when a room names an agent that
    takes requests from neither your owner nor you (as `create_room` is),
    when the kickoff mentions an agent
    that does not accept messages from you, when you ask for a room with the
    same kickoff as one you already made further up the same path (the run is
    then paused until your owner lets it continue), when the run was paused
    or stopped, or while another room you asked for is still being created.
    The refusal says which, and what to do.

    Args:
        yaml: The template text. A top-level ``room:`` makes one room; a
            ``group:`` with a ``rooms:`` list (and optional ``links:``) makes
            a room group, which an agent is refused: only a workspace admin
            puts rooms in a group, and an agent acts without its owner's
            admin reach. Either may declare ``params:`` with defaults and
            descriptions; placeholders are filled in before provisioning.
        inputs: Values for declared params. A required param with no default
            must be supplied here, or provisioning fails naming it.

    Returns:
        For a room: ``{room_id, room_name, attached_reference_ids,
        created_reference_ids, created_document_ids, role_names,
        failed_attachments}``. For a group: ``{group_id, group_name,
        rooms: [...], errors: [...]}``.
    """
    async with _refusals_reported("create_room_from_yaml"):
        if is_v2_text(yaml):
            return await _run_document(
                yaml, inputs, {}, template_name=None, source=None, plugin_run=None
            )
        return await _provision_as_agent(
            yaml,
            inputs,
            template_name=None,
            new_agents=[],
            room_addressing={},
            plugin_run=None,
        )


async def _acting_for() -> ActingFor:
    """The calling agent and the owner it acts for, or a clear error for an
    agent with no owner."""
    agent_id = get_agent_id()
    protocol = get_protocol()
    async with protocol.session_factory() as session:
        agent = await protocol.agent_store.get(session, agent_id)
        if agent is None:
            raise ValueError(f"Unknown agent: {agent_id}")
        owner_id = await acting_owner_id(session, agent)
        owner = await session.get(User, owner_id) if owner_id else None
        if owner is None:
            raise ValueError(
                f"Agent {agent_id} has no owner and cannot provision rooms"
            )
    return ActingFor(agent=agent, owner=owner)


@asynccontextmanager
async def _refusals_reported(operation_name: str) -> AsyncIterator[None]:
    """Report a request refused on purpose, then let the refusal reach the
    agent as it would have anyway (see ``agent_refusals``)."""
    try:
        yield
    except AgentRefused as refusal:
        protocol = get_protocol()
        agent_id = get_agent_id()
        async with protocol.session_factory() as session:
            agent = await protocol.agent_store.get(session, agent_id)
        record_refusal(
            getattr(protocol, "telemetry", None),
            agent_id=agent_id,
            agent_name=agent.name if agent else agent_id,
            operation=operation_name,
            refusal=refusal,
        )
        raise


async def _provision_as_agent(
    yaml: str | None,
    inputs: dict[str, Any] | None,
    *,
    template_name: str | None,
    new_agents: Sequence[NewAgentPlan],
    room_addressing: dict[str, list[str]],
    plugin_run: PluginRun | None,
) -> dict[str, Any]:
    """Create the agents and rooms a document describes, as the calling
    agent: the one path for a document an agent writes, a template it runs
    and a plug-in's action (``plugin_run``), so the run guards in ``agent_runs`` apply
    the same to all.

    ``new_agents`` are created first, as managed agents of the owner, once
    every check of the agents and the rooms has passed; when the rooms then
    fail, they are deleted again. ``yaml`` is None for a template that
    creates agents and no room.
    """
    protocol = get_protocol()
    acting = await _acting_for()
    agent, owner = acting.agent, acting.owner
    # An agent acts for its owner but not with the owner's admin reach: a
    # document it writes or a template it runs attaches only what the owner
    # could attach as a member, never another person's private reference.

    tenant_id = require_tenant_id()
    creator: TemplateAgents | None = None
    checked: list[CheckedAgent] = []
    if new_agents:
        if management_port() is not None:
            permission = await management_permission()
            if isinstance(permission, str):
                raise AgentsNotCreated(
                    [
                        Problem(p.slot, "cannot_manage_agents", permission)
                        for p in new_agents
                    ]
                )
        new_agents = asking_instead_of_default_bypass(new_agents)
        if unconfirmed := owner_confirmation_problems(new_agents):
            raise AgentsNotCreated(unconfirmed)
        creator = TemplateAgents(
            protocol=protocol,
            management=management_port(),
            broker=protocol.service_broker,
            listen_timeout=LISTEN_TIMEOUT_SECONDS,
        )
        checked = await creator.check(tenant_id, owner.id, new_agents)
    created_names = {plan.name for plan in new_agents}

    if yaml is None:
        if creator is None:
            raise ValueError("The template describes no agent and no room")
        created = await creator.create(tenant_id, owner.id, checked)
        return {"created_agents": _created_view(created)}

    rooms_yaml = protocol.room_yaml_service()
    # As the owner without admin reach, plus the rooms the agent is in.
    reader = RoomReader(
        Principal(owner.id, is_admin=False, is_operator=False), agent_id=agent.id
    )
    inputs = await rooms_yaml.resolve_defaults(yaml, inputs, reader=reader)
    builtins = await rooms_yaml.builtins_for(
        user_id=owner.id, name=owner.name, email=owner.email, text=yaml, inputs=inputs
    )
    parsed = await rooms_yaml.read_template(yaml, inputs=inputs, builtins=builtins)
    if isinstance(parsed.spec, GroupSpec):
        # Without the owner's admin reach, which filing rooms in a group needs.
        require_group_filing(False)
    await rooms_yaml.check_entity_params(parsed, reader=reader)
    await rooms_yaml.check_bridges(parsed, creator=builtins["$creator"])
    check_room_setup(
        room_specs_of(parsed), kickoff=parsed.kickoff, plugin_run=plugin_run
    )
    room_specs = (
        [(r, r.kickoff or brief_of(r)) for r in parsed.spec.rooms]
        if isinstance(parsed.spec, GroupSpec)
        else [(parsed.spec, parsed.kickoff or brief_of(parsed.spec))]
    )
    await _require_agents_exist(
        [n for spec, _ in room_specs for n in spec.agents if n not in created_names]
    )
    await rooms_yaml.check_invites(parsed, user_id=owner.id, agent_id=agent.id)
    kickoffs = [
        (text, list(spec.agents), dict(spec.aliases or {}))
        for spec, text in room_specs
        if text
    ]
    async with protocol.run_service().agent_creating(
        agent,
        owner_name=owner.name,
        from_room_id=await connected_room(),
        kickoffs=kickoffs,
        pending=pending_addressing(new_agents, owner.id, room_addressing),
    ) as origin:
        created = (
            []
            if creator is None
            else await creator.create(tenant_id, owner.id, checked)
        )
        room_made = opening_rooms_as_made(creator, tenant_id, created, room_addressing)
        try:
            if isinstance(parsed.spec, GroupSpec):
                group_result = await rooms_yaml.provision_group(
                    parsed.spec,
                    user_id=owner.id,
                    is_admin=False,
                    is_operator=False,
                    creator_name=builtins["$creator"],
                    origin=origin,
                    template_name=template_name,
                    on_room_made=room_made,
                    plugin_run=plugin_run,
                )
                result = group_result.model_dump()
            else:
                room_result = await rooms_yaml.provision(
                    parsed.spec,
                    kickoff=parsed.kickoff,
                    user_id=owner.id,
                    is_admin=False,
                    is_operator=False,
                    creator_name=builtins["$creator"],
                    origin=origin,
                    template_name=template_name,
                    on_room_made=room_made,
                    plugin_run=plugin_run,
                )
                result = room_result.model_dump()
            if creator is not None and room_addressing:
                await creator.open_to_rooms(
                    tenant_id, created, room_addressing, room_ids_of(result)
                )
        except Exception as error:
            if creator is None or not created:
                raise
            raise await creator.undone(
                created, f"the rooms could not be created: {error}"
            ) from error
    if new_agents:
        result["created_agents"] = _created_view(created)
    return result


def _created_view(created: Sequence[CreatedAgent]) -> list[dict[str, Any]]:
    return [
        {
            "slot": agent.slot,
            "agent_id": agent.agent_id,
            "name": agent.name,
            "machine": agent.machine,
            "listening": agent.listening,
        }
        for agent in created
    ]


async def _require_agents_exist(names: list[str]) -> None:
    """Every agent the rooms name must exist, checked before anything is
    created and reported all at once rather than one per try."""
    protocol = get_protocol()
    wanted = list(dict.fromkeys(names))
    async with protocol.session_factory() as session:
        found = {
            a.name for a in await protocol.agent_store.get_by_names(session, wanted)
        }
    missing = [n for n in wanted if n not in found]
    if missing:
        raise AgentRefused(
            "missing_agents",
            "Nothing was created: no agent is called "
            f"{', '.join(missing)}. list_agents shows the ones that exist.",
        )


def _agent_templates() -> AgentTemplates:
    protocol = get_protocol()
    return AgentTemplates(
        TemplateStore(),
        max_bytes=protocol.config.template_max_bytes,
        telemetry=protocol.telemetry,
    )


@operation
async def get_template_guide() -> dict[str, Any]:
    """How to write a template: the language, and the schema this server
    checks documents against.

    Read it before writing a document for ``create_room_from_yaml`` or
    ``save_template``. ``guide`` explains the keys, params, placeholders and
    kickoff with an example; ``schema`` is the JSON Schema of the room and
    group documents the server accepts.

    Returns:
        ``{guide, schema}``.
    """
    return {"guide": TEMPLATE_GUIDE, "schema": template_json_schema()}


async def _room_plugin(room_kind: str | None) -> dict[str, Any]:
    """The plug-in that owns a room's kind and its actions' names: what an
    agent in the room needs to make another room like it."""
    if room_kind is None:
        return {"plugin": None, "plugin_actions": []}
    async with get_protocol().session_factory() as session:
        owner = await _plugins().owner_of_kind(session, room_kind)
    if owner is None:
        return {"plugin": None, "plugin_actions": []}
    return {"plugin": owner.slug, "plugin_actions": [a["name"] for a in owner.actions]}


def _plugins() -> Plugins:
    plugins = get_protocol().plugins
    if plugins is None:
        raise RuntimeError("Plug-ins are not wired on this server")
    return plugins


@gated_operation(PLUGIN_OPERATIONS)
async def list_plugins() -> list[dict[str, Any]]:
    """List the plug-ins installed in this workspace: what each brings and the
    actions it offers.

    A plug-in may keep items in rooms (its ``item_types``), serve screens of
    its own, own kinds of room that only its actions make (a design room is
    made by the design playground's action, never by ``create_room``), and
    name the agents it needs. Run an action with ``run_plugin_action``.

    Returns:
        ``[{slug, name, description, item_types: [{name, accesses}],
        room_kinds, agents: [{key, description}], settings, actions: [{name,
        title, agents_may_run, params: [{name, type, multiple, required,
        default, description}]}]}]``, by slug. ``agents_may_run`` false
        means only a person may run it, from the plug-in's screens. A param
        of type ``agent`` takes an agent's name, ``person`` a member's user
        id (``get_my_context`` lists them), ``boolean`` true or false; a
        ``multiple`` one takes a list. ``settings`` are the plug-in's own,
        such as which agent plays each of its ``agents``; an action's
        description says when one fills a param.
    """
    async with get_protocol().session_factory() as session:
        installed = await _plugins().list_plugins(session)
    return [
        {
            "slug": plugin.slug,
            "name": plugin.name,
            "description": plugin.description,
            "item_types": [
                {"name": t["name"], "accesses": list(t["accesses"])}
                for t in plugin.item_types
            ],
            "room_kinds": list(plugin.room_kinds),
            "agents": [
                {"key": a["key"], "description": a["description"]}
                for a in plugin.agents
            ],
            "settings": dict(plugin.settings),
            "actions": [
                {
                    "name": action["name"],
                    "title": action["title"],
                    "agents_may_run": action["agentsMayRun"],
                    "params": action_params(action["template"]),
                }
                for action in plugin.actions
            ],
        }
        for plugin in installed
    ]


@gated_operation(PLUGIN_OPERATIONS)
async def run_plugin_action(
    plugin: str, action: str, params: dict[str, Any]
) -> dict[str, Any]:
    """Run a plug-in's action: the rooms (and any agents) it describes are
    made as you, the way ``run_template`` runs a template, with your owner
    put in every room it makes.

    Only an action that lets agents run it (``agents_may_run`` in
    ``list_plugins``) is run for you; anything ``run_template`` refuses is
    refused here too, and the call is refused, making nothing, when a param
    is missing or names something that is not here. A room's brief is
    posted as your kickoff, with your authority.

    Args:
        plugin: The plug-in's slug, from ``list_plugins`` (or a room's
            ``plugin``).
        action: The action's name, from ``list_plugins`` (or a room's
            ``plugin_actions``).
        params: Values for the action's params, by name; ``{}`` when it
            takes none or every one has a default.

    Returns:
        As ``run_template``: for a room ``{room_id, room_name, ...}``, for a
        group ``{group_id, group_name, rooms, errors}``, plus
        ``created_agents`` when it created agents.
    """
    protocol = get_protocol()
    async with _refusals_reported("run_plugin_action"):
        async with protocol.session_factory() as session:
            runnable = await _plugins().runnable(session, plugin, action)
        if not runnable.agents_may_run:
            raise PluginError(
                403,
                "ACTION_NOT_FOR_AGENTS",
                f"Action {action!r} of plug-in {plugin!r} is run by a person, "
                "from the plug-in's screens; ask your owner to run it.",
            )
        return await _run_document(
            runnable.text,
            params,
            {},
            template_name=runnable.template_name,
            source=None,
            plugin_run=runnable.run,
        )


def _packages() -> PluginPackages:
    packages = get_protocol().plugin_packages
    if packages is None:
        raise RuntimeError("Plug-ins' packages are not wired on this server")
    return packages


@gated_operation(PLUGIN_OPERATIONS)
async def list_plugin_versions(plugin: str) -> dict[str, Any]:
    """List the versions uploaded for a plug-in Switch hosts: each upload of
    its package is a version, and one of them at most is live.

    For a plug-in your owner made (they, or an agent of theirs, uploaded its
    first version), or any plug-in when your owner is a workspace admin;
    anyone else is refused. A plug-in whose screens Switch does not host has
    no versions.

    Args:
        plugin: The plug-in's slug. It need not be installed: a first
            version is uploaded before the plug-in exists.

    Returns:
        ``{versions: [{version, note, files, bytes, published_by: {kind, id,
        name}, created_at, live, preview_url}], live_version}``, newest
        first. ``published_by.kind`` is "user" or "agent". ``live`` is true
        for the one version served to everyone, ``live_version`` its number,
        or null when none is. ``preview_url`` is where that version alone is
        served, live or not, to a workspace admin signed in there; whoever
        made the plug-in opens it from their Apps page in the dashboard.
    """
    protocol = get_protocol()
    _agent, owner, is_admin = await protocol.plugin_maker(
        get_agent_id(), "list a plug-in's versions"
    )
    packages = _packages()
    async with protocol.session_factory() as session:
        first = await packages.first_version(session, plugin)
        if not is_admin and not await packages.made_by(session, first, owner.id):
            raise PermissionError(
                f"Plug-in {plugin!r} is not one your owner made, and your "
                "owner is not an admin of this workspace: only its maker or "
                "a workspace admin sees its versions."
            )
        live = await packages.live_version(session, plugin)
        versions = await packages.versions(session, plugin)
    return {
        "versions": [
            {
                "version": version.version,
                "note": version.note,
                "files": version.files,
                "bytes": version.bytes,
                "published_by": {
                    "kind": version.published_by_kind,
                    "id": version.published_by_id,
                    "name": version.published_by_name,
                },
                "created_at": version.created_at.isoformat(),
                "live": version.version == live,
                "preview_url": packages.preview_url(version),
            }
            for version in versions
        ],
        "live_version": live,
    }


@gated_operation(PLUGIN_OPERATIONS)
async def get_plugin_publish_pass(plugin: str) -> dict[str, Any]:
    """Get a pass to upload a version of a plug-in Switch hosts, and the
    address to upload it at.

    A version is a folder holding the plug-in's manifest as ``plugin.json``
    (with ``"screens": {"hosted": true}``) and its built web app under
    ``ui/``, ``ui/index.html`` among it. Write ``pass`` to
    ``<folder>/.publish-pass`` with your file-writing tool, never in a
    command or a message, then fetch the publish script once and run it:

        curl -fsS <url>/publish.py -o publish-plugin.py
        python3 publish-plugin.py --url <url> --note "what changed" <folder>/

    It prints the new version's number and its preview address. The version
    is a draft, your owner's: it shows on their Apps page in the dashboard
    and nothing live changes until it is made live
    (``request_plugin_version_live``, for a workspace admin's agent; anyone
    else's owner asks an admin, who sees the draft on their own Apps page).

    Any agent somebody owns may publish a plug-in under a slug nobody has
    used, and later versions of a plug-in its owner made. Giving a package
    to someone else's plug-in is for a workspace admin's agent.

    Args:
        plugin: The slug the package's ``plugin.json`` carries. The plug-in
            need not be installed yet: its first version installs it once
            made live.

    Returns:
        ``{pass, url, expires_at}``. The pass lasts five minutes
        (``expires_at``, ISO 8601) and is for this plug-in alone; ask for a
        new one rather than keeping it.
    """
    protocol = get_protocol()
    agent, owner, is_admin = await protocol.plugin_maker(
        get_agent_id(), "publish a plug-in"
    )
    if not SLUG_PATTERN.fullmatch(plugin) or plugin in RESERVED_SLUGS:
        raise ValueError(
            f"{plugin!r} is not a plug-in's slug: a lowercase letter, then up "
            "to 39 lowercase letters, digits or hyphens, and not one of "
            f"{', '.join(sorted(RESERVED_SLUGS))}."
        )
    packages = _packages()
    packages.require_apps_address()
    if not is_admin:
        async with protocol.session_factory() as session:
            first = await packages.first_version(session, plugin)
            taken = first is not None or await packages.is_installed(session, plugin)
            if taken and not await packages.made_by(session, first, owner.id):
                raise PermissionError(
                    f"There is already a plug-in {plugin!r} in this workspace "
                    "that your owner did not make, and only a workspace admin "
                    "can give it a package. Pick another slug for yours."
                )
    expires_at = int(datetime.now(UTC).timestamp()) + PUBLISH_PASS_SECONDS
    return {
        "pass": sign_publish_pass(
            protocol.config.keyring,
            PublishClaims(
                tenant=require_tenant_id(),
                slug=plugin,
                owner=owner.id,
                agent=agent.id,
                agent_name=agent.name,
                exp=expires_at,
            ),
        ),
        "url": publish_url(caller_switch_url(), protocol.config.https_hosts),
        "expires_at": datetime.fromtimestamp(expires_at, UTC).isoformat(),
    }


@gated_operation(PLUGIN_OPERATIONS)
async def request_plugin_version_live(plugin: str, version: int) -> dict[str, Any]:
    """Ask your owner to make a version of a plug-in Switch hosts live: the
    one served to everyone in the workspace. A plug-in not installed yet is
    installed from that version's manifest; an installed one is changed to
    it. Going back to an older version is the same call.

    This call changes nothing: the request is posted in the room you are
    connected to, saying which version, its note, what is live now and what
    the version's manifest changes, and waits for your owner to press
    Approve on Switch's notice or send ``!agent-change plugin:<slug>
    confirm`` there within ten minutes. Only your owner can approve it,
    never you or another agent. Tell the person what it changes and how
    your owner approves it, and do not report it as done.

    Only for an agent whose owner is a workspace admin; anyone else is
    refused.

    Args:
        plugin: The plug-in's slug.
        version: The version's number, from ``list_plugin_versions`` or the
            publish script's answer.

    Returns:
        ``{status: "awaiting_confirmation", plugin, version, agent_name,
        owner, fields, needs_confirmation_for, confirm_with,
        expires_in_seconds, message}``. ``agent_name`` is what the request
        is held under, ``plugin:<slug>``, and ``confirm_with`` what your
        owner sends. Refused when there is no such version, when it is
        already the one live, and while another request for this plug-in
        waits in this room.
    """
    protocol = get_protocol()
    caller_id = get_agent_id()
    _agent, owner = await protocol.plugin_publisher(
        caller_id, "ask for a plug-in's version to be made live"
    )
    room_id = await require_connected_room()
    async with protocol.session_factory() as session:
        going = await _packages().going_live(session, plugin, version)
    if going.live_version == version:
        raise ValueError(
            f"Nothing was asked: version {version} of plug-in {plugin!r} is "
            "already the one live."
        )
    return await hold_plugin_version_live(
        protocol, room_id=room_id, caller_id=caller_id, owner=owner, going=going
    )


@operation
async def list_templates(
    query: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """List the templates on this workspace that you can use.

    That is the templates that come with Switch (ids starting ``official:``,
    saved by "Switch"), less any a workspace admin removed from the
    workspace, then every shared template plus your owner's private ones.
    Each row says who saved it (a person, or which agent) and ``can_edit``:
    whether you may change or delete it, which is true only for templates
    you saved.

    Args:
        query: Only templates whose name or description contains this.
        kind: Only this kind: ``room``, ``group`` or ``agent``.

    Returns:
        ``[{id, name, description, kind, visibility, saved_by, can_edit}]``,
        newest first.
    """
    protocol = get_protocol()
    async with _refusals_reported("list_templates"):
        acting = await _acting_for()
        async with protocol.session_factory() as session:
            return await _agent_templates().listing(
                session, acting, query=query, kind=kind
            )


@operation
async def get_template(template_id: str) -> dict[str, Any]:
    """Read one saved template: the document, the inputs it takes, and the
    agents it would create.

    Use it before ``run_template`` to know what to fill in. ``params`` are
    the inputs (``required`` is as the template writes it; a param with no
    default usually needs a value). ``agent_slots`` lists the agents an agent
    or team template would create, as managed agents of your owner: each
    slot's ``machine`` (or a ``machine`` param) says where it runs, and
    ``provider``, ``model``, ``directory`` and ``connections`` what it is.
    A slot with only a ``location`` (this computer or an SSH host) runs on
    the machine of that name, or else the first online machine of your
    owner's that can run it. ``allow_existing`` says whether an
    existing agent may stand in for it instead (``run_template``'s
    ``agents``).

    Args:
        template_id: The id from ``list_templates``.

    Returns:
        ``{id, name, description, kind, visibility, saved_by, can_edit,
        params: [{name, type, description, default, required, if}],
        agent_slots: [{name, description, allow_existing, provider, machine,
        location, model, directory, connections: [{service, access,
        repos}]}], content}``. Slot fields are as the template writes them,
        ``{param}`` placeholders included (a setting a param says for every
        agent shows as that ``{param}``); null where it says nothing.
    """
    protocol = get_protocol()
    async with _refusals_reported("get_template"):
        acting = await _acting_for()
        async with protocol.session_factory() as session:
            return await _agent_templates().describe(session, acting, template_id)


@operation
async def run_template(
    template_id: str,
    inputs: dict[str, Any] | None = None,
    agents: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create the agents and rooms a saved template describes, as you, the
    same way ``create_room_from_yaml`` does with a document you write.

    Everything ``create_room_from_yaml`` says about kickoffs and refusals
    applies here too, and the run is listed under the template's name in
    Switch Console. A person has one switch-buddy per workspace: running
    switch-buddy's template for an owner who has one is refused
    (``buddy_exists``), naming it.

    An agent or team template creates its agents as managed agents of your
    owner, each on the machine its entry names (``machine:`` or a ``machine``
    param), before the rooms. That needs agent management on this server and
    the "can manage agents" capability, and each machine online with the
    provider installed and logged in. Everything is checked first: when
    anything would fail, nothing is created and the refusal lists every
    problem with its reason code. If the rooms then fail, the agents created
    are deleted again. Confirm what will be created with the person asking
    first: it starts real agents on their machines. An agent with bypass mode
    on, ``permissionMode: bypassPermissions`` in its ``advanced_config``,
    ``can_manage_agents: true``, ``addressing: anyone`` or any
    ``connections`` is refused (``needs_owner_confirmation``): your owner
    confirms those, so ask them to run the template, or create the agent
    without them with ``create_agent``.

    Args:
        template_id: The id from ``list_templates``.
        inputs: Values for the template's params (see ``get_template``),
            including a ``machine`` or ``provider`` param. A ``bridge`` param
            also takes ``"Switch Console"``: the room is then on no messaging
            app, with your owner in it as one of their Switch Console chats
            (only where the server has group chats).
        agents: Existing agents to stand in for slots instead of creating
            them, ``{slot name: agent name}``, the slot named as
            ``get_template`` lists it or as it reads with your inputs. Only a
            slot whose entry says ``allow_existing: true`` takes one.

    Returns:
        As ``create_room_from_yaml``: for a room ``{room_id, room_name, ...}``,
        for a group ``{group_id, group_name, rooms, errors}``; plus, when it
        created agents, ``created_agents``: each ``{slot, agent_id, name,
        machine, listening}``, ``listening`` false when the agent was not
        taking events before its rooms were made, so the kickoff may not have
        reached it. Check them with ``list_managed_agents`` as after
        ``create_agent``. A template with no room returns only
        ``created_agents``.
    """
    protocol = get_protocol()
    async with _refusals_reported("run_template"):
        acting = await _acting_for()
        async with protocol.session_factory() as session:
            template = await _agent_templates().load(session, acting, template_id)
            content, name = template.content, template.name
        result = await _run_document(
            content,
            inputs,
            agents or {},
            template_name=name,
            source=source_of(template),
            plugin_run=None,
        )
        report_template_run(
            protocol.telemetry,
            template_id=template.id,
            run_by_kind="agent",
            result=result,
        )
        await _count_run(template.id)
        return result


async def _count_run(template_id: str) -> None:
    """Count a run that has already made its agents and rooms. A failure here
    is not the run's: it is logged, and the run goes uncounted rather than
    reported as failed to an agent that might then run it again."""
    try:
        async with get_protocol().session_factory() as session:
            await TemplateStore().record_run(session, template_id, run_by=None)
            await session.commit()
    except Exception:
        logger.exception("Could not count a run of template %s", template_id)


async def _run_document(
    content: str,
    inputs: dict[str, Any] | None,
    filled: dict[str, str],
    *,
    template_name: str | None,
    source: InstallSource | None,
    plugin_run: PluginRun | None,
) -> dict[str, Any]:
    """Work a template's agents and rooms out of its document and create
    them, as the calling agent. With a `source`, the agents it creates are
    recorded as that template's install, to be updated from it.
    `plugin_run` is the plug-in whose action this is."""
    protocol = get_protocol()
    acting = await _acting_for()
    rooms_yaml = protocol.room_yaml_service()
    if is_v2_text(content):
        # A version 2 condition may read a messaging app or room param
        # whose value is the first candidate the server has.
        inputs = await rooms_yaml.resolve_defaults(
            content,
            inputs,
            reader=RoomReader(
                Principal(acting.owner.id, is_admin=False, is_operator=False),
                agent_id=acting.agent.id,
            ),
        )
    builtins = await rooms_yaml.builtins_for(
        user_id=acting.owner.id,
        name=acting.owner.name,
        email=acting.owner.email,
        text=content,
        inputs=inputs,
    )
    plan = await asyncio.to_thread(
        plan_template,
        content,
        filled,
        inputs or {},
        builtins=builtins,
        machines=await _owners_machines(),
        providers=offered_provider_ids(protocol.config.feature_flags),
    )
    template_id = None if source is None else source.template_id
    async with one_buddy_per_person(
        protocol.session_factory,
        require_tenant_id(),
        acting.owner.id,
        template_id,
        plan.new_agents,
    ):
        with making_from_template(template_id):
            result = await _provision_as_agent(
                plan.document,
                plan.inputs or None,
                template_name=template_name,
                new_agents=plan.new_agents,
                room_addressing=plan.room_addressing,
                plugin_run=plugin_run,
            )
        if source is not None:
            await record_install(
                protocol.session_factory,
                require_tenant_id(),
                owner_id=acting.owner.id,
                source=source,
                document=content,
                inputs=inputs or {},
                builtins=builtins,
                plans=plan.new_agents,
                created=result.get("created_agents") or [],
                telemetry=protocol.telemetry,
                created_by_kind="agent",
            )
    return result


async def _owners_machines() -> list[dict[str, Any]] | None:
    """The owner's machines, for a template's machine and provider choices;
    None when this agent cannot see them (no agent management, or no
    capability), which the run's checks then report."""
    port = management_port()
    if port is None:
        return None
    permission = await management_permission()
    if isinstance(permission, str):
        return None
    return await port.list_machines(permission.tenant_id, permission.owner.id)


@operation
async def save_template(
    name: str,
    description: str,
    yaml: str,
    visibility: str = "private",
    bypass_warnings: bool = False,
) -> dict[str, Any]:
    """Save a template to this workspace, so it can be found and run again.

    It is saved for your owner and marked as saved by you; only you can
    change or delete it afterwards. Its kind (room, group or agent) is read
    from the document.

    Args:
        name: A name your owner does not already use for a template.
        description: One line on what it creates.
        yaml: The template document, as ``create_room_from_yaml`` takes it.
        visibility: ``private`` (only your owner sees it) or ``shared``
            (everyone on the workspace sees it, only you change it).
        bypass_warnings: Leave false. A document with warnings, such as an
            agent it never says which provider runs, is then refused and the
            warnings listed, so you can fix them or advise whoever asked
            first. Set true only to save it anyway: Switch Console will not
            create an agent from it until what a warning names is fixed.

    Returns:
        ``{id, name, kind, visibility, warnings}``. ``warnings`` lists what
        was saved past with ``bypass_warnings``; empty otherwise.
    """
    protocol = get_protocol()
    async with _refusals_reported("save_template"):
        acting = await _acting_for()
        async with protocol.session_factory() as session:
            template, warnings = await _agent_templates().save(
                session,
                acting,
                name=name,
                description=description,
                content=yaml,
                visibility=visibility,
                bypass_warnings=bypass_warnings,
            )
            await session.commit()
            return {
                "id": template.id,
                "name": template.name,
                "kind": template.kind,
                "visibility": visibility,
                "warnings": warnings,
            }


@operation
async def update_template(
    template_id: str,
    name: str | None = None,
    description: str | None = None,
    yaml: str | None = None,
    visibility: str | None = None,
    bypass_warnings: bool = False,
) -> dict[str, Any]:
    """Change a template you saved. Only the fields you pass change.

    Templates saved by a person, or by another agent, cannot be changed by
    you; save your own version under another name instead.

    A new ``yaml`` with warnings is refused unless ``bypass_warnings`` is
    true, as in ``save_template``.

    Returns:
        ``{id, name, kind, visibility, version, warnings}``. ``warnings``
        lists what was saved past with ``bypass_warnings``; empty otherwise.
    """
    protocol = get_protocol()
    async with _refusals_reported("update_template"):
        acting = await _acting_for()
        async with protocol.session_factory() as session:
            template, warnings = await _agent_templates().update(
                session,
                acting,
                template_id,
                name=name,
                description=description,
                content=yaml,
                visibility=visibility,
                bypass_warnings=bypass_warnings,
            )
            await session.commit()
            return {
                "id": template.id,
                "name": template.name,
                "kind": template.kind,
                "visibility": "shared"
                if template.read_visibility == "public"
                else "private",
                "version": template.version,
                "warnings": warnings,
            }


@operation
async def delete_template(template_id: str) -> dict[str, Any]:
    """Delete a template you saved. Templates saved by a person or another
    agent cannot be deleted by you.

    Returns:
        ``{id, name}`` of the deleted template.
    """
    protocol = get_protocol()
    async with _refusals_reported("delete_template"):
        acting = await _acting_for()
        async with protocol.session_factory() as session:
            name = await _agent_templates().delete(session, acting, template_id)
            await session.commit()
            return {"id": template_id, "name": name}


@operation
async def list_agents(
    name_contains: str | None = None,
    owner_name: str | None = None,
    known_agent_type: str | None = None,
) -> list[dict[str, Any]]:
    """List the agents registered on this Switch instance.

    Unlike `list_participants` (which is scoped to the connected room), this
    lists every agent on the instance. Use the optional filters to narrow the
    result; they are ANDed together, and omitting one ignores it.

    Args:
        name_contains: Case-insensitive substring to match against agent names.
        owner_name: Return only agents owned by the user with this exact name.
        known_agent_type: Return only agents of this known-agent type (e.g.
            "claude-code").

    Returns:
        A list of agent summaries (sorted by name), each
        {id, name, description, icon_url, display_name, connector_type,
        connection_model, tool_count, model_count, owner_id, owner_name,
        oauth_client_id, created_at, parent_agent_id, known_agent_type,
        known_agent_options}.
        `known_agent_options` and `oauth_client_id`, how an agent is set up
        on its owner's machine, are null unless your owner owns the agent.
        `icon_url` is null when the agent has no icon set. `display_name` is
        null when the agent has no display name set; fall back to `name`.
        Address agents by `name`: `display_name` is a human label that routes
        nothing, and `name_contains` matches `name` alone.
        Use `get_agent_detail` for the full detail of one agent.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    return await protocol.list_agents(
        agent_id, name_contains, owner_name, known_agent_type
    )


@operation
async def get_agent_detail(agent_id: str) -> dict[str, Any]:
    """Get full detail for an agent on this Switch instance.

    Readable for any agent (not just your own). Use it to inspect another
    agent's configuration, capabilities, room memberships, and live sessions.
    A room your owner cannot read is not named in it, and nor is a session
    there. Unless your owner owns the agent, `known_agent_options` and
    `oauth_client_id` (how it is set up on its owner's machine) are null, and
    so is a session's `controller_id` (the device it runs on) unless your
    owner also administers the workspace, whose admins see every device.

    Args:
        agent_id: The target agent's id (from `list_participants` or
            `list_all_rooms`/`get_room_detail`).

    Returns:
        {id, name, description, icon_url, display_name, connector_type,
        connection_model, tool_count, model_count, owner_id, owner_name,
        oauth_client_id, created_at, parent_agent_id, known_agent_type,
        known_agent_options, agent_type, can_manage_agents,
        integration_profile, tools, models, rooms, sessions, children,
        addressing}.
        `icon_url` is null when the agent has no icon set. `display_name` is
        null when the agent has no display name set; fall back to `name`.
        Address agents by `name`; `display_name` routes nothing.
        `can_manage_agents` is whether the agent's owner lets it list their
        machines and create agents on them, where agent management runs.
        A session's `created_at` dates its stored record and is null for a
        live connection or controller without a record.
        `addressing` is who may address the agent, and so who may answer
        its questions and approvals in a room (outside one, only its owner).
        To let more people or agents address an agent, yourself included,
        call `request_agent_rule`: its owner approves it in the room.
        It is {policy} for another agent, {policy, rules} when you look
        yourself up. `policy` is "owner_only" (its owner alone),
        "owner_and_owner_agents" (its owner and any agent they own),
        "anyone" or "custom". `rules` are the policy's rules, empty for
        "anyone"; a sender is let in when any rule matches. Each is {rooms,
        room_groups, users, agents, owner, owner_agents, platform}: a
        dimension is "*" (any) or a list of {id, name}, empty meaning none,
        with `users` named by their chat username; `owner` admits the owner
        (`owner_name`), `owner_agents` their agents, `platform` Switch itself.
    """
    caller_id = get_agent_id()
    protocol = get_protocol()
    detail = await protocol.get_agent_detail(caller_id, agent_id)
    addressing = await protocol.get_agent_addressing(caller_id, agent_id)
    return {
        **agent_facing_detail(detail),
        "addressing": addressing.model_dump(exclude_none=True),
    }


@operation
async def request_agent_deletion(agent_id: str) -> dict[str, Any]:
    """Ask for another agent of your owner's to be deleted. Nothing is deleted
    by this call: a person has to confirm.

    Requires the "can manage agents" capability. The request is posted in the
    room you are connected to, and only the agent's owner or a workspace admin
    can carry it out, by replying `!delete-agent <name> confirm` within two
    minutes; otherwise it lapses. Confirm with the person asking before you
    call this, and tell them what to send.

    Refused for an agent of another owner, yourself, and an agent that can
    manage agents.

    Args:
        agent_id: The agent to delete (`id` from `list_agents`).

    Returns:
        {"agent_name", "status": "awaiting_confirmation", "confirm_with",
        "expires_in_seconds"}.
    """
    caller_id = get_agent_id()
    await permitted_to_manage()
    room_id = await require_connected_room()
    protocol = get_protocol()
    try:
        name = await protocol.request_agent_deletion(
            caller_agent_id=caller_id, target_agent_id=agent_id, room_id=room_id
        )
    except AgentRenameRefused as exc:
        raise ValueError(str(exc)) from exc
    return {
        "agent_name": name,
        "status": "awaiting_confirmation",
        "confirm_with": f"!delete-agent {name} confirm",
        "expires_in_seconds": int(CONFIRM_SECONDS),
    }


@operation
async def update_agent_detail(
    agent_id: str,
    name: str | None = None,
    description: str | None = None,
    display_name: str | None = None,
    icon_url: str | None = None,
    addressing: str | None = None,
    mid_turn_delivery: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    advanced_config: dict[str, Any] | None = None,
    instructions: str | None = None,
    auto_mode: bool | None = None,
    auto_approve: bool | None = None,
    directory: str | None = None,
    isolation: str | None = None,
    machine: str | None = None,
    desired_state: str | None = None,
) -> dict[str, Any]:
    """Change an agent your owner owns, and return its fresh detail.

    Owner-only: the agent's owner must be your own owner (a permission error
    otherwise), and never yourself: your own settings are your owner's to
    change, in Switch Console. The one thing you may ask for yourself is who
    can talk to you: call `request_agent_rule`, and your owner approves it
    in the room. Omit a field to leave it unchanged.

    Any agent:
        name: Rename it: the identifier people type and mention (lowercase
            letters, digits, '.', '-', '_'). Requires the "can manage agents"
            capability, like the managed fields below; without it the call is
            refused with a sentence to relay. Pass `display_name` with it when
            the label is the name written out ("Notes Writer" for
            notes-writer); otherwise the label stays. Rooms, roles, aliases and
            credentials follow; its handle on each chat platform is renamed
            too. Refused for a name in use, one that clashes with an alias or
            role in its rooms or a handle on a chat platform, a subagent, and a
            parent of subagents.
        description: What the agent is for.
        display_name: Human label shown next to its name; "" clears it.
        icon_url: An https link to its icon; "" clears it. A server with
            third-party avatars off refuses one on dicebear.com or
            ui-avatars.com.
        addressing: Who can address it: "owner_only" (your owner alone, not
            even their other agents, you included), "owner_and_owner_agents"
            (your owner and any agent they own) or "anyone". Opening it wider
            than it is waits for your owner to confirm (below). To let in
            particular people or agents, or anyone in some rooms only, call
            `request_agent_rule` instead.
        mid_turn_delivery: What a message sent while it is working does:
            "steer" (the default) hands it to the running turn, whoever sent
            it and from wherever; "queue" always runs it as a turn of its own
            once the running one ends. Providers that cannot steer always
            queue.

    A managed agent (one `list_managed_agents` shows) only, and only with the
    "can manage agents" capability:
        provider: A provider's id, as `list_machines` reports it, such as
            "claude" for Claude Code.
        model: The model to run; "" for the provider's default.
        advanced_config: The provider's advanced settings, replacing the
            current ones whole, keyed by the fields `get_advanced_config`
            lists, e.g. {"effort": "high"}; {} clears them. When changing
            `provider`, pass the new provider's settings (or {}) too.
        instructions: Its system prompt (at most 32 KiB).
        auto_mode: Auto mode: the provider's own automatic review lets safe
            actions run without asking and still asks a person before risky
            ones. On by default for new agents, except OpenCode's: its auto
            mode has no review and runs every command without asking, so
            turn it on for OpenCode only when the person asks for that.
        auto_approve: Bypass mode: run every tool without any permission
            check; overrides `auto_mode`. Unsafe; ask for it only when the
            person explicitly asks.
        directory: Working directory on its machine; "" for the machine's
            own workspace for the agent, whose path Switch fills in.
        isolation: "shared" (inside the machine's controller) or "isolated"
            (a process of its own).
        machine: Move it to this machine (`id` or exact `name` from
            `list_machines`).
        desired_state: "running" or "stopped".
    The machine must be online with the provider installed and logged in;
    otherwise nothing is changed and the error gives a reason code to relay.
    Changes reach the agent's running sessions on their own, with no reset:
    a session mid-turn picks them up when the turn ends, and a running
    conversation is told its new instructions.

    Your owner confirms a change that widens what the agent may do on its
    own, or who may reach it: turning `auto_approve` or `auto_mode` on,
    `advanced_config` with `permissionMode` "bypassPermissions" or "auto", a
    new `directory` (other than "" for the machine's own workspace), `machine`
    or `provider`, `addressing` wider than it is now ("anyone", or
    "owner_and_owner_agents" for an agent your owner's agents cannot address
    yet), or `instructions` for an agent that has bypass on (`auto_approve`,
    or `permissionMode` "bypassPermissions") once the call is made. That is
    not made by this call: it is posted in the room you are
    connected to (connect to one first), with the other managed fields of the
    same call, and waits for your owner to press Approve on Switch's notice
    or send `!agent-change <name> confirm` there within ten minutes;
    otherwise it expires, and your owner can reopen it for another ten
    minutes with the notice's Ask again button or `!agent-change <name>
    again`. Only the owner can confirm it, never you or another agent, and
    one change per agent waits at a time. Tell the person what it changes
    and how to approve it.
    Turning bypass or auto mode off, any other `permissionMode`, a narrower
    `addressing`, and every other field apply at once, as does a value the
    agent already has.

    Returns:
        The `get_agent_detail` shape plus `managed`: for a managed agent, the
        entry `list_managed_agents` shows for it (provider, model,
        advanced_config, auto_mode, auto_approve, machine, desired_state,
        actual, revision); null when
        the agent is not managed or you cannot manage agents. Plus `renamed`
        when `name` changed it: `{old_name, bridge_failures,
        templates_mentioning_old_name}` — each chat platform that could not be
        updated yet (the rename stands; it catches up when its bridge next
        starts), and saved templates whose text still says the old name.
        Plus `awaiting_confirmation` when a change waits for your owner:
        `{status, agent_name, owner, fields, needs_confirmation_for,
        confirm_with, expires_in_seconds, message}`, with `managed` showing
        the agent as it still is.
    """
    caller_id = get_agent_id()
    protocol = get_protocol()
    refuse_managing_self(agent_id)
    await protocol.require_same_owner(caller_id, agent_id)
    profile = AgentProfileUpdate.parse(
        description=description,
        display_name=display_name,
        icon_url=icon_url,
        addressing=addressing,
        mid_turn_delivery=mid_turn_delivery,
        third_party_avatars=protocol.config.third_party_avatars_enabled,
    )
    changes = ManagedAgentChanges(
        provider=provider,
        model=model,
        advanced_config=advanced_config,
        instructions=instructions,
        auto_mode=auto_mode,
        auto_approve=auto_approve,
        directory=directory,
        isolation=isolation,
        machine=machine,
        desired_state=desired_state,
    )
    rename_label: str | None = None
    if name is not None:
        # A rename changes what everyone types to reach the agent, so an agent
        # may only do it with the same capability that lets it change an
        # agent's model or machine. People rename from the gateway or with
        # the chat commands, under the owner-only rule.
        await permitted_to_manage()
        current = await protocol.get_agent_detail(caller_id, agent_id)
        rename_label = current.display_name if display_name is None else display_name
        # Checked before any managed change is made, and made after them: a
        # refused rename then changes nothing, and a refused managed change
        # leaves the name as it was.
        try:
            await protocol.check_rename(
                agent_id=agent_id, new_name=name, display_name=rename_label
            )
        except AgentExistsError as exc:
            raise ValueError(str(exc)) from exc
    elif "display_name" in profile.columns:
        await protocol.check_display_name(agent_id, profile.columns["display_name"])
    port = management_port()
    managed: dict[str, Any] | None = None
    held: dict[str, Any] | None = None
    managed_now: dict[str, Any] | None = None
    confirming: tuple[str, ...] = ()
    if not changes.is_empty():
        if port is None:
            raise ValueError(
                "Nothing was changed: agent management is not enabled on this "
                "Switch server, so no agent has a provider, model, machine or "
                "run state Switch can set."
            )
        permitted = await permitted_to_manage()
        managed_now = await port.managed_agent(
            permitted.tenant_id, permitted.owner.id, agent_id
        )
        if managed_now is not None:
            confirming = fields_to_confirm(changes, managed_now)
        if confirming:
            await port.check_managed_agent_changes(
                permitted.tenant_id, permitted.owner.id, agent_id, changes
            )
    policy_now = (
        await current_addressing(protocol, agent_id) if addressing is not None else None
    )
    opens_addressing = addressing is not None and addressing_widens(
        policy_now, addressing
    )
    if confirming or opens_addressing:
        held = await hold_change(
            protocol,
            port,
            room_id=await require_connected_room(),
            caller_id=caller_id,
            owner=await owner_of(protocol, agent_id),
            agent_id=agent_id,
            changes=changes if confirming else None,
            addressing=addressing if opens_addressing else None,
            managed_now=managed_now,
            policy_now=policy_now,
            confirming=confirming + (("addressing",) if opens_addressing else ()),
        )
    if opens_addressing:
        profile = AgentProfileUpdate(
            columns={
                key: value
                for key, value in profile.columns.items()
                if key != "addressing_policy"
            }
        )
    if confirming:
        managed = managed_now
    elif not changes.is_empty():
        assert port is not None
        managed = await port.update_managed_agent(
            permitted.tenant_id, permitted.owner.id, agent_id, changes, protocol
        )
    elif port is not None:
        permission = await management_permission()
        if not isinstance(permission, str):
            managed = await port.managed_agent(
                permission.tenant_id, permission.owner.id, agent_id
            )
    renamed: dict[str, Any] | None = None
    if name is not None:
        try:
            result = await protocol.rename_agent(
                agent_id=agent_id, new_name=name, display_name=rename_label
            )
        except AgentExistsError as exc:
            raise ValueError(str(exc)) from exc
        if result.old_name != result.new_name:
            renamed = {
                "old_name": result.old_name,
                "bridge_failures": result.bridge_failures,
                "templates_mentioning_old_name": result.templates_mentioning_old_name,
            }
    detail = await protocol.update_agent_detail(caller_id, agent_id, profile)
    who_may_address = await protocol.get_agent_addressing(caller_id, agent_id)
    response = {
        **agent_facing_detail(detail),
        "addressing": who_may_address.model_dump(exclude_none=True),
        "managed": managed,
    }
    if renamed is not None:
        response["renamed"] = renamed
    if held is not None:
        response["awaiting_confirmation"] = held
    profile_given = {
        "description": description,
        "display_name": display_name,
        "icon_url": icon_url,
        "addressing": addressing,
        "mid_turn_delivery": mid_turn_delivery,
    }
    applied = [
        field
        for field, value in profile_given.items()
        if value is not None and not (field == "addressing" and opens_addressing)
    ]
    applied += ["name"] if renamed is not None else []
    applied += [] if confirming else list(changed_fields(changes))
    if applied:
        await record_change_by_agent(
            protocol, caller_id=caller_id, agent_id=agent_id, fields=applied
        )
    return response


@operation
async def get_room_detail(room_id: str) -> dict[str, Any]:
    """Get full detail for a room you are a member of.

    You must be a member of the room (assigned to it); this does not have to
    be the room your session is currently connected to. Fails with a
    permission error if you are not a member.

    Args:
        room_id: The Switch room id (UUID string).

    Returns:
        {id, name, description, channel_type, admin_mode, instructions,
        matrix_room_id, created_at, bridge_id, bridge_display_name,
        external_channel_id, channel_url (an https link that opens the room's
        channel on its app, or null), room_kind (the plug-in's kind of room
        this is, a lowercase slug, or null), plugin and plugin_actions (the
        slug of the plug-in that owns that kind and its actions' names, which
        `run_plugin_action` runs; null and [] for an ordinary room), group_id,
        group_name,
        group_path (the group's
        root-first ancestry, e.g. "Parent / Child"; null when standalone),
        agent_names, agent_statuses (keyed by agent name), connected_user_names,
        aliases (per-room agent aliases, keyed by agent name → alias),
        agent_room_settings (what each agent runs with in this room in place
        of its own settings, keyed by agent name: `model`, `advanced_config`
        and `instructions`, each only when set; an agent that runs here as it
        does everywhere is absent),
        roles (the room's assumable roles, mirroring list_roles: each entry has
        name, exclusive, instructions_preview, held_by (holder objects with
        presence), and assumable_by_me),
        items and item_types (the room's items, kept by plugins, as
        list_room_items returns them),
        skills (the room's skills you get: `name` and `description`, read
        each with `read_skill`; `yours_instead: true` where your own skill of
        that name is the one you use; absent where skills are off)}.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    detail = await protocol.get_room_detail(agent_id, room_id)
    skills = await _room_skills_for(protocol, agent_id, room_id)
    return {
        **detail.model_dump(),
        **await _room_plugin(detail.room_kind),
        **({"skills": skills} if skills is not None else {}),
    }


async def _room_skills_for(
    protocol: Any, agent_id: str, room_id: str
) -> list[dict[str, Any]] | None:
    """The room's skills as this agent is told of them (`room_skill_index`),
    or None with skills off."""
    flags = protocol.config.feature_flags
    if not skills_enabled(flags):
        return None
    async with tenant_session(protocol.session_factory, require_tenant_id()) as session:
        return await room_skill_index(session, agent_id, room_id, flags=flags)


@operation
async def update_room(
    room_id: str,
    name: str | None = None,
    description: str | None = None,
    instructions: str | None = None,
    admin_mode: bool | None = None,
    join_event_listeners: dict[str, bool] | None = None,
    bridge_id: str | None = None,
    channel_type: str | None = None,
    external_channel_id: str | None = None,
    aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Update attributes of a room you are a member of.

    You must be a member of the room (assigned to it); fails with a
    permission error otherwise. Only the fields you pass are changed —
    omit (leave as None) any attribute you want to keep unchanged.

    Args:
        room_id: The Switch room id (UUID string).
        name: New room name, or None to leave unchanged.
        description: New room description, or None to leave unchanged.
        instructions: New room-specific instructions, or None to leave
            unchanged.
        admin_mode: New admin-mode flag, or None to leave unchanged.
        join_event_listeners: Partial map of agent name → whether that agent
            should receive `room_join` and `room_leave` events in this room. Only the named
            agents change; omit to leave all memberships unchanged. Each named
            agent must already be a member of the room.
        bridge_id: Move the room onto this collaboration bridge. A fresh
            external channel is provisioned on the target bridge and the
            room's current agents are re-added, then the old bridge is detached
            (the old external channel is left in place on its platform but is
            no longer synced). Human users are NOT carried over — their
            identities are bridge-specific — so re-invite them to the new
            channel manually. Call `list_bridges` for valid ids. Omit to leave
            the room's bridge unchanged. This sets or moves a bridge only — it
            cannot remove one.
        channel_type: Visibility for the newly provisioned channel when
            `bridge_id` is set — "channel_public" or "channel_private". Omit
            to keep the room's current privacy. Ignored unless `bridge_id` is
            given.
        external_channel_id: Bind to this EXISTING channel on the target
            bridge instead of provisioning a new one — e.g. to move a room
            back onto a channel it previously used (channels are left in place
            on a bridge change, so the old one still exists). The id must be a
            real channel on the target bridge whose bridge bot is a member,
            and one the bridge serves: a channel belonging to another Discord
            server than the bridge's is refused. A private channel is refused
            unless your owner, through the account they linked on that
            platform, is a member of the channel, and a room
            moved onto a channel that is not public is made private. Ignored
            unless `bridge_id` is given.
        aliases: Per-room agent aliases to set, keyed by agent name → alias.
            `@<alias>` then addresses that agent in the room like its real
            name. Pass an empty string ("") as the value to clear an agent's
            alias. Only the agents you name are touched; others keep their
            current alias. An alias may contain only letters, digits, '.',
            '-', '_' and must not clash with an agent's real name, a room
            role, or another alias. Omit to leave aliases unchanged.

    Returns:
        The full, updated room detail (same shape as get_room_detail),
        including the room's current `aliases` map.
    """
    if name is not None:
        refuse_hidden_characters(name)
    check_length("description", description, DESCRIPTION_MAX_CHARS)
    check_length("instructions", instructions, INSTRUCTIONS_MAX_CHARS)
    agent_id = get_agent_id()
    protocol = get_protocol()
    detail = await protocol.update_room(
        agent_id,
        room_id,
        name=name,
        description=description,
        instructions=instructions,
        admin_mode=admin_mode,
        join_event_listeners=join_event_listeners,
        bridge_id=bridge_id,
        channel_type=channel_type,
        external_channel_id=external_channel_id,
        aliases=aliases,
    )
    return detail.model_dump()


@operation
async def archive_room(room_id: str) -> dict[str, Any]:
    """Archive a room you are a member of, hiding it from the default active
    room lists once its work is complete.

    Archiving is metadata-only and fully reversible: the room, its
    members, and any bridge channel are left intact, and the room can still
    be connected to and read. It simply stops appearing in `list_rooms` /
    `list_all_rooms` (and the management UI) unless archived rooms are
    explicitly requested. Use this for ephemeral rooms (e.g. a finished
    feature-implementation or bug-fix room) to keep the active list tidy.
    Reverse it with `unarchive_room`.

    Your owner must be the room's owner or a room admin; fails with a
    permission error otherwise.

    Args:
        room_id: The Switch room id (UUID string).

    Returns:
        The full, updated room detail (same shape as get_room_detail).
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    detail = await protocol.set_room_archived(agent_id, room_id, True)
    return detail.model_dump()


@operation
async def unarchive_room(room_id: str) -> dict[str, Any]:
    """Unarchive a room you are a member of, restoring it to the default
    active room lists.

    The inverse of `archive_room`. Your owner must be the room's owner or a
    room admin; fails with a permission error otherwise.

    Args:
        room_id: The Switch room id (UUID string).

    Returns:
        The full, updated room detail (same shape as get_room_detail).
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    detail = await protocol.set_room_archived(agent_id, room_id, False)
    return detail.model_dump()
