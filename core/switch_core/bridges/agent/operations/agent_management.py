"""Agent operations on the owner's agent management: machines and managed agents.

These exist only on a server running agent management
(the `agent_management` feature flag): they are declared in their own operation group,
and the group is enabled when the process wiring hands over management's
implementation of `AgentManagementPort` (`enable_agent_management`). Until
then they are on neither front door.

An agent acts here for its owner, on its owner's machines, and only when its
owner has turned on its "can manage agents" capability (`agents.can_manage_agents`).
The capability is the agent's, so it is checked on the agent the call is made
as, however that call authenticated: with the agent's own key, or a controller
acting as the agent. Listing is gated too, since it discloses the owner's
infrastructure.

`request_room_settings` and `request_own_settings` are the exception: any
managed agent may ask for settings of its own, in the room it is in or
everywhere, because asking changes nothing. Its owner approves it in the room.
An agent that can manage agents sets another of its owner's agents' settings
for one room itself (`set_agent_room_settings`), as it does that agent's own.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from switch_core.bridges.agent.agent_change_requests import (
    changed_fields,
    hold_change,
    hold_new_agent,
    hold_room_settings,
    new_agent_fields_to_confirm,
    owner_of,
    record_change_by_agent,
    record_new_agent_by_agent,
    skips_permission_checks,
)
from switch_core.bridges.agent.operations.context import (
    get_agent_id,
    get_protocol,
    require_connected_room,
)
from switch_core.bridges.agent.operations.registry import (
    disable_operation_group,
    enable_operation_group,
    gated_operation,
)
from switch_core.bridges.agent.protocol.agent_management import (
    AgentManagementPort,
    ManagedAgentChanges,
    NewManagedAgent,
)
from switch_core.bridges.agent.registration_bootstrap import acting_owner_id
from switch_core.db.models import User, require_tenant_id
from switch_core.providers.registry import (
    new_agent_auto_approve,
    new_agent_auto_mode,
)
from switch_core.session_notices import without_session_notices
from switch_core.tenant_context import current_tenant_id

AGENT_MANAGEMENT_OPERATIONS = "agent_management"

CAPABILITY_LABEL = "can manage agents"

# What a workspace agent management isn't on for is told, everywhere: the
# controller routes, the Console-side routes, an agent's tools and a template
# run (the hosted config's `management_tenant_ids`).
WORKSPACE_NOT_ENABLED_MESSAGE = (
    "Agent management isn't turned on for this workspace on this server."
)


def _every_workspace(_tenant_id: str) -> bool:
    return True


_port: AgentManagementPort | None = None
_workspace_allowed: Callable[[str], bool] = _every_workspace
# Whether a workspace list is set at all: with one, a call with no workspace
# bound sees agent management as off (fail closed) rather than on.
_restricted = False


def enable_agent_management(
    port: AgentManagementPort,
    workspace_allowed: Callable[[str], bool] = _every_workspace,
    restricted: bool = False,
) -> None:
    """Make the agent-management operations exist, served by `port`, for the
    workspaces `workspace_allowed` admits (management's own rule).
    `restricted`: a workspace list is set."""
    global _port, _workspace_allowed, _restricted
    _port = port
    _workspace_allowed = workspace_allowed
    _restricted = restricted
    enable_operation_group(AGENT_MANAGEMENT_OPERATIONS)


def disable_agent_management() -> None:
    """Take the agent-management operations away again."""
    global _port, _workspace_allowed, _restricted
    disable_operation_group(AGENT_MANAGEMENT_OPERATIONS)
    _port = None
    _workspace_allowed = _every_workspace
    _restricted = False


def management_port() -> AgentManagementPort | None:
    """Management's implementation, or None when agent management is off,
    for the bound workspace too: a workspace it isn't turned on for sees it
    as off, so a template run or an agent's context can't list machines or
    create managed agents there."""
    if _port is None:
        return None
    tenant_id = current_tenant_id()
    if tenant_id is None:
        # No workspace to check: closed when a list is set, as before when not.
        return None if _restricted else _port
    if not _workspace_allowed(tenant_id):
        return None
    return _port


def management_off_reason() -> str:
    """Why `management_port()` is off for this call, in words for a person: the
    workspace when agent management runs here but not for it, else the server."""
    if _port is not None:
        return WORKSPACE_NOT_ENABLED_MESSAGE
    return (
        "agent management is not turned on here, "
        "so it cannot create agents on a device."
    )


def _management() -> AgentManagementPort:
    if _port is None:
        raise RuntimeError(
            "agent-management operations were called without a management "
            "implementation; enable_agent_management was never called"
        )
    return _port


@dataclass(frozen=True)
class Permitted:
    tenant_id: str
    owner: User


async def management_permission() -> Permitted | str:
    """The calling agent's owner, once the agent is allowed to act on the
    owner's agent management; otherwise the sentence saying why not."""
    agent_id = get_agent_id()
    protocol = get_protocol()
    async with protocol.session_factory() as session:
        agent = await protocol.agent_store.get(session, agent_id)
        if agent is None:
            raise ValueError(f"Unknown agent: {agent_id}")
        owner_id = await acting_owner_id(session, agent)
        if owner_id is None:
            return (
                f"Agent {agent.name} has no owner, and only an agent acting for "
                "its owner can manage agents."
            )
        if not agent.can_manage_agents:
            return (
                f"Agent {agent.name} is not allowed to manage agents. Ask your "
                f"owner to enable '{CAPABILITY_LABEL}' for {agent.name} on its "
                "agent page in the Switch gateway."
            )
        owner = await session.get(User, owner_id)
        if owner is None:
            return (
                f"Agent {agent.name}'s owner no longer exists, so it cannot "
                "manage agents."
            )
    tenant_id = current_tenant_id() or agent.tenant_id or require_tenant_id()
    if not _workspace_allowed(tenant_id):
        return WORKSPACE_NOT_ENABLED_MESSAGE
    return Permitted(tenant_id=tenant_id, owner=owner)


def refuse_managing_self(agent_id: str) -> None:
    """Refuse an agent changing itself: its settings, permissions and services
    are its owner's to change, never its own."""
    if agent_id == get_agent_id():
        raise PermissionError(
            "An agent can't change its own settings, permissions or services. "
            "Your owner changes them on your page in Switch Console. To let "
            "more people or agents talk to you, call request_agent_rule: your "
            "owner approves it in the room. To run with another model, advanced "
            "settings or instructions, call request_room_settings for the room "
            "you are in alone or request_own_settings for everywhere: your "
            "owner approves either in the room. To use a service your owner "
            "connected, call request_own_service: your owner approves that too."
        )


async def permitted_to_manage() -> Permitted:
    """The calling agent's owner, once the agent is allowed to act on the
    owner's agent management; a clear refusal otherwise."""
    permission = await management_permission()
    if isinstance(permission, str):
        raise PermissionError(permission)
    return permission


@gated_operation(AGENT_MANAGEMENT_OPERATIONS)
async def list_machines() -> list[dict[str, Any]]:
    """List your owner's machines: the computers that can run managed agents.

    Requires the "can manage agents" capability, which your owner turns on for
    you; without it the call is refused with a sentence to relay. Only your
    owner's machines are listed, never anyone else's, and revoked (removed)
    machines are left out.

    Returns:
        A list of machines, each {id, name, description, kind, state,
        last_seen_at, providers, agents_running}.
        `kind` is "console" (Switch Console's own machine), "daemon" (a
        headless controller) or "ec2". `state` is "online" (connected to Switch
        now), "offline" (was connected, and is not now: stopped, asleep, off
        or disconnected) or "unknown" (has never connected).
        `providers` lists the agent CLIs the machine last reported, each
        {provider, installed, version, auth, problem}, `auth` being "ok",
        "missing", "expired" or "unknown", and `problem` why its login does
        not work, in the machine's words, or null when it said nothing.
        `agents_running` counts the managed agents
        whose process the machine last reported as running, null before it
        has reported. Pass a machine's `id` or exact `name` to `create_agent`.
    """
    permitted = await permitted_to_manage()
    return await _management().list_machines(permitted.tenant_id, permitted.owner.id)


@gated_operation(AGENT_MANAGEMENT_OPERATIONS)
async def get_advanced_config(provider: str) -> list[dict[str, Any]]:
    """List the advanced settings a managed agent of this provider can carry.

    Requires the "can manage agents" capability. These are the keys
    `create_agent` and `update_agent_detail` accept in `advanced_config` for
    the provider, the same "Advanced configuration" Switch Console offers.

    Args:
        provider: A provider's id, as `list_machines` reports it, such as
            "claude" for Claude Code. An unknown id is refused with the ids
            Switch runs.

    Returns:
        A list of fields, each {key, label, type, help, placeholder, options,
        catalogue}. `type` is "text" or "textarea" (a string), "number",
        "boolean", "list" (a list of strings) or "select" (one of `options`).
        `options` is a select's choices, each {value, label}, the first being
        {"value": "", ...}: that one means unset, so leave the key out rather
        than sending "". `catalogue` is null, or {kind: "model"} for a model
        name, or {kind: "model-variant", model_field} for a variant of the
        model named by that field. An empty list means the provider has no
        advanced settings. Leave a setting out of `advanced_config` to leave it
        unset; never send null, "" or [].
    """
    await permitted_to_manage()
    return _management().advanced_config_fields(provider)


@gated_operation(AGENT_MANAGEMENT_OPERATIONS)
async def create_agent(
    name: str,
    description: str,
    machine: str,
    provider: str,
    model: str | None = None,
    advanced_config: dict[str, Any] | None = None,
    instructions: str = "",
    directory: str | None = None,
    auto_mode: bool | None = None,
    auto_approve: bool | None = None,
    display_name: str | None = None,
    icon_url: str | None = None,
    start: bool = True,
) -> dict[str, Any]:
    """Create a new managed agent for your owner, running on one of their machines.

    Requires the "can manage agents" capability, which your owner turns on for
    you. The new agent is owned by your owner (not by you), runs on the
    machine you name, and can be addressed by your owner and your owner's
    other agents (you included) until they say otherwise. It does not get the
    "can manage agents" capability itself.
    Confirm the name, machine and provider with the person asking before you
    call this: it creates a real agent on their computer.

    An agent with bypass mode on (`auto_approve`, or `permissionMode`
    "bypassPermissions" in `advanced_config`), or a `directory` other than
    its machine's own workspace for it, is not created by this call: your
    owner confirms it themselves. Every check is made first, then
    the request is posted in the room you are connected to (connect to one
    first) and waits for your owner to press Approve on Switch's notice or
    send `!agent-change <name> confirm` there within ten minutes; otherwise
    it expires and nothing is created, and your owner can reopen it for
    another ten minutes with the notice's Ask again button or `!agent-change
    <name> again`. Only the owner can confirm it, never you or another agent.
    Tell the person what it creates and how to approve it.

    The machine must be online and have the provider installed and logged in.
    When it is not, nothing is created and the error says why (with a reason
    code such as `controller_offline`, `provider_not_installed`,
    `provider_login_missing` or `provider_login_expired`); relay it as it is.

    Args:
        name: The new agent's name, unique on this Switch instance; it is what
            people address it by.
        description: What the agent is for, shown to people and agents.
        machine: The machine's `id`, or its exact `name`, from
            `list_machines`. A name shared by several machines is refused with
            the candidates listed; pass the id instead.
        provider: The agent CLI to run, by its id as `list_machines` reports
            it, such as "claude" for Claude Code. An unknown id is refused
            with the ids Switch runs.
        model: The model to run, or null for the provider's default.
        advanced_config: The provider's advanced settings, such as
            {"effort": "high"} for Claude Code or Codex, keyed by the fields
            `get_advanced_config(provider)` lists; a field left out is left
            unset. Each value is checked against that field. Null for none.
        instructions: Standing instructions for the agent (at most 32 KiB).
        directory: The working directory on the machine, or null for the
            machine's own workspace for the agent; Switch fills that path in
            when the machine has reported where it keeps workspaces, and the
            machine makes the directory if it is missing. Any other directory
            must be an absolute path with no `..` in it, must already exist
            there, and waits for your owner to confirm it.
        auto_mode: Auto mode: the provider's own automatic review lets safe
            actions run without asking and still asks a person before risky
            ones. Null for the provider's default: on where the provider has
            such a review. OpenCode's, Factory Droid's and GitHub Copilot's
            auto modes can run risky commands without asking, so a new agent on
            any of them asks its owner before each action; pass true for one
            only when the person asks for that after being told so.
            Cursor, Pi, Kiro, Cline, DeepSeek Harness and Hermes have no auto
            mode, so they default to false. False with `auto_approve` also false asks
            for every action.
        auto_approve: Bypass permissions: the agent runs every tool without
            any permission check, and this overrides `auto_mode`. Defaults to
            true for Cursor, which has no automatic review over ACP, and for
            Pi on a Switch Cloud machine, which has no review either; false
            for other providers, and for Pi on a person's own computer. An
            explicit false, or an explicit `auto_mode=false`, keeps it off.
            Unsafe elsewhere; set it only when the person explicitly asks for
            bypass. Either way, bypass waits for your owner to confirm it, so
            say so in a Cursor or cloud Pi agent's proposal, and pass false if
            the person wants it to ask instead.
        display_name: A human label shown next to `name`, or null for none.
        icon_url: An https link to the agent's icon, or null for the icon
            its name generates, the same one Switch Console offers first. A
            server with third-party avatars off generates none, and the agent
            then shows each platform's default icon.
        start: Start the agent now (true) or create it stopped (false).

    Returns:
        {agent_id, name, machine: {id, name}, desired_state, hint}.
        `desired_state` is "running" or "stopped". Check the agent with
        `list_managed_agents` straight away; while its `actual` is still
        null, "pending" or "starting", check again every 2 seconds, for at
        most a minute. When it waits for your owner instead: {status:
        "awaiting_confirmation", agent_name, owner, machine: {id, name},
        fields, needs_confirmation_for, confirm_with, expires_in_seconds,
        message}, and nothing exists yet.
    """
    permitted = await permitted_to_manage()
    port = _management()
    protocol = get_protocol()
    spec = NewManagedAgent(
        name=name,
        description=description,
        display_name=display_name,
        icon_url=icon_url,
        machine=machine,
        provider=provider,
        model=model,
        advanced_config={} if advanced_config is None else advanced_config,
        instructions=without_session_notices(instructions),
        directory=directory,
        auto_mode=new_agent_auto_mode(provider) if auto_mode is None else auto_mode,
        auto_approve=(
            (new_agent_auto_approve(provider) and auto_mode is None)
            if auto_approve is None
            else auto_approve
        ),
        isolation="shared",
        start=start,
    )
    placement = await port.check_new_agent(
        permitted.tenant_id, permitted.owner.id, spec
    )
    if (
        auto_approve is None
        and auto_mode is None
        and not spec.auto_approve
        and new_agent_auto_approve(provider, cloud=placement.cloud)
    ):
        # Placed on a Switch Cloud machine, a provider with no review of its
        # own (Pi) starts with bypass on, which waits for the owner below.
        spec = replace(spec, auto_approve=True)
    confirming = new_agent_fields_to_confirm(spec, placement)
    if confirming:
        return await hold_new_agent(
            protocol,
            port,
            room_id=await require_connected_room(),
            caller_id=get_agent_id(),
            owner=permitted.owner,
            spec=spec,
            placement=placement,
            confirming=confirming,
        )
    created = await port.create_agent(
        permitted.tenant_id, permitted.owner.id, spec, protocol
    )
    await record_new_agent_by_agent(protocol, caller_id=get_agent_id(), created=created)
    return created


@gated_operation(AGENT_MANAGEMENT_OPERATIONS)
async def list_managed_agents() -> list[dict[str, Any]]:
    """List your owner's managed agents: where each runs, and whether it is up.

    Requires the "can manage agents" capability. Use it to check that an agent
    you created with `create_agent` came up.

    Returns:
        A list of managed agents, each {agent_id, name, display_name,
        description, provider, model, advanced_config, auto_mode,
        auto_approve, directory, machine, desired_state, actual, revision}.
        `auto_mode` is whether the provider's automatic review decides which
        actions need a person's approval. `auto_approve` is bypass: it runs
        every tool without asking anyone, whatever `auto_mode` says.
        `directory` is the working directory the definition names (null only
        when its machine has not said where it keeps workspaces).
        `machine` is {id, name, state} (null when the agent is not placed on
        a machine), `state` being "online", "offline", "unknown" or "revoked".
        `desired_state` is what your owner wants: "running" or "stopped".
        `actual` is what the machine last reported for the agent,
        {process, reason, detail, applied_revision, since, directory}, or
        null before it has reported on it; `process` is one of "pending",
        "starting", "running", "stopping", "stopped", "crashed" or "failed",
        and `reason` says why when it is crashed or failed. `actual.directory`
        is where it runs, null until the machine has resolved it. `revision` is the
        definition's revision: the agent runs the current definition once
        `actual.applied_revision` equals it.
    """
    permitted = await permitted_to_manage()
    return await _management().list_managed_agents(
        permitted.tenant_id, permitted.owner.id
    )


@gated_operation(AGENT_MANAGEMENT_OPERATIONS)
async def request_room_settings(
    model: str | None = None,
    advanced_config: dict[str, Any] | None = None,
    instructions: str | None = None,
    reset: bool = False,
) -> dict[str, Any]:
    """Ask your owner to let you run with settings of your own in the room
    you are connected to: another model, advanced settings, or instructions
    added to yours.

    Use it when someone asks you to work differently in this room ("use a
    stronger model here", "higher effort in this room"). This call changes
    nothing: the request is posted in the room and waits for your owner to
    press Approve on Switch's notice or send `!agent-change <your name>
    confirm` there within ten minutes. Only your owner can approve it, never
    you or another agent. Approved, the settings apply to this room alone,
    from your next conversation there; everywhere else you run as before.
    Tell the person what it changes and how your owner approves it, and do
    not report it as done.

    Only an agent Switch runs on a machine has settings to change. What an
    agent may do (its provider, folder, permission mode, tools) is the same
    in every room and is not set here. Needs no "can manage agents".

    Args:
        model: The model to run in this room.
        advanced_config: Advanced settings for this room, merged over your
            own key by key, such as {"effort": "high"}. `get_advanced_config`
            lists your provider's; `permissionMode`, `tools`,
            `disallowedTools`, `isolation` and `webSearch` cannot be set for
            one room.
        instructions: Instructions for this room, added after your own.
        reset: True to ask to run in this room as you do everywhere, with
            none of the above; give nothing else with it.

    What you leave out stays as the room has it now.

    Returns:
        {status: "awaiting_confirmation", agent_name, owner, fields,
        needs_confirmation_for, confirm_with, expires_in_seconds, message}.
        Everything is checked first, so a setting your provider does not
        take, or one a room cannot have, is refused with the reason and
        nothing is posted. Refused too while another request about you waits
        in this room.
    """
    caller_id = get_agent_id()
    protocol = get_protocol()
    room_id = await require_connected_room()
    port = management_port()
    if port is None:
        raise PermissionError(management_off_reason())
    change = {
        key: value
        for key, value in (
            ("model", model),
            ("advanced_config", advanced_config),
            (
                "instructions",
                None if instructions is None else without_session_notices(instructions),
            ),
        )
        if value is not None
    }
    if reset and change:
        raise ValueError(
            "Nothing was asked: give reset alone, or the settings to change."
        )
    tenant_id = require_tenant_id()
    was = await port.room_settings(tenant_id, caller_id, room_id)
    if reset:
        if was is None:
            raise ValueError(
                "Nothing was asked: you have no settings of your own in this room."
            )
        settings = None
    else:
        settings = await port.changed_room_settings(
            tenant_id, caller_id, room_id, change
        )
        if settings == was:
            raise ValueError(
                "Nothing was asked: you already run with those settings in this room."
            )
    owner = await owner_of(protocol, caller_id)
    async with protocol.session_factory() as session:
        agent = await protocol.agent_store.get(session, caller_id)
    if agent is None:
        raise ValueError(f"Unknown agent: {caller_id}")
    return await hold_room_settings(
        protocol,
        room_id=room_id,
        caller_id=caller_id,
        owner=owner,
        agent=agent,
        settings=settings,
        was=was,
    )


@gated_operation(AGENT_MANAGEMENT_OPERATIONS)
async def request_own_settings(
    model: str | None = None,
    advanced_config: dict[str, Any] | None = None,
    instructions: str | None = None,
) -> dict[str, Any]:
    """Ask your owner to change your own settings everywhere: your model,
    advanced settings, or instructions.

    Use it when someone asks you to work differently in general ("use a
    stronger model from now on"). When they mean only the room you are in,
    use `request_room_settings` instead, and when it is not clear which they
    mean, ask them. This call changes nothing: the request is posted in the
    room you are connected to and waits for your owner to press Approve on
    Switch's notice or send `!agent-change <your name> confirm` there within
    ten minutes. Only your owner can approve it, never you or another agent.
    Approved, it applies by itself, with no reset, in every room where you
    have no settings of your own. Tell the person what it changes and how
    your owner approves it, and do not report it as done.

    Only an agent Switch runs on a machine has settings to change. What you
    may do (your provider, folder, machine, permission mode, tools) and who
    may talk to you are not changed here: your owner changes those on your
    page in Switch Console. Needs no "can manage agents".

    Args:
        model: The model to run; "" for your provider's default.
        advanced_config: Advanced settings, merged over your own key by key,
            such as {"effort": "high"}. `get_advanced_config` lists your
            provider's; `permissionMode`, `tools`, `disallowedTools`,
            `isolation` and `webSearch` cannot be asked for.
        instructions: Your instructions, replacing the ones you have.

    What you leave out stays as it is.

    Returns:
        {status: "awaiting_confirmation", agent_name, owner, fields,
        needs_confirmation_for, confirm_with, expires_in_seconds, message}.
        Everything is checked first, so a setting your provider does not
        take, or one that cannot be asked for, is refused with the reason and
        nothing is posted. Refused too while another request about you waits
        in this room.
    """
    caller_id = get_agent_id()
    protocol = get_protocol()
    room_id = await require_connected_room()
    port = management_port()
    if port is None:
        raise PermissionError(management_off_reason())
    tenant_id = require_tenant_id()
    owner = await owner_of(protocol, caller_id)
    managed_now = await port.managed_agent(tenant_id, owner.id, caller_id)
    if managed_now is None:
        raise ValueError(
            "Nothing was asked: you are not an agent Switch runs on a machine, "
            "so you have no settings Switch can change."
        )
    merged: dict[str, Any] | None = None
    if advanced_config is not None:
        askable = {
            field["key"] for field in port.room_settings_fields(managed_now["provider"])
        }
        refused = sorted(set(advanced_config) - askable)
        if refused:
            raise ValueError(
                f"Nothing was asked: {', '.join(refused)} cannot be asked for. "
                "Either your provider does not take it, or it changes what you "
                "may do, which your owner sets on your page in Switch Console."
            )
        merged = {**managed_now["advanced_config"], **advanced_config}
        if merged == managed_now["advanced_config"]:
            merged = None
    if model is not None and (model or None) == managed_now["model"]:
        model = None
    changes = ManagedAgentChanges(
        provider=None,
        model=model,
        advanced_config=merged,
        instructions=(
            None if instructions is None else without_session_notices(instructions)
        ),
        auto_mode=None,
        auto_approve=None,
        directory=None,
        isolation=None,
        machine=None,
        desired_state=None,
    )
    if changes.is_empty():
        raise ValueError(
            "Nothing was asked: give a model, advanced settings or instructions "
            "that differ from the ones you have."
        )
    await port.check_managed_agent_changes(tenant_id, owner.id, caller_id, changes)
    return await hold_change(
        protocol,
        port,
        room_id=room_id,
        caller_id=caller_id,
        owner=owner,
        agent_id=caller_id,
        changes=changes,
        addressing=None,
        managed_now=managed_now,
        policy_now=None,
        confirming=changed_fields(changes),
    )


@gated_operation(AGENT_MANAGEMENT_OPERATIONS)
async def set_agent_room_settings(
    agent_name: str,
    room_id: str | None = None,
    model: str | None = None,
    advanced_config: dict[str, Any] | None = None,
    instructions: str | None = None,
    reset: bool = False,
) -> dict[str, Any]:
    """Set what another of your owner's agents runs with in one room: another
    model, advanced settings, or instructions added to its own.

    Needs "can manage agents", and applies at once, as changing that agent's
    own model does: the agent picks it up by itself once it is idle, with no
    reset. `get_room_detail` shows what each agent runs with in a room
    (`agent_room_settings`). For yourself, use `request_room_settings`.

    One change waits for your owner: `instructions` for an agent that skips
    every permission check (bypass on). It is posted in the room you are
    connected to, which must be the room it is for, and your owner approves
    it there as for `update_agent_detail`.

    Args:
        agent_name: The agent, one of your owner's that Switch runs on a
            machine and that is in the room.
        room_id: The room; omit for the room you are connected to.
        model: The model to run in the room.
        advanced_config: Advanced settings for the room, merged over the
            agent's own key by key, such as {"effort": "high"};
            `permissionMode`, `tools`, `disallowedTools`, `isolation` and
            `webSearch` cannot be set for one room.
        instructions: Instructions for the room, added after the agent's own.
        reset: True to have it run in the room as it does everywhere; give
            no setting with it.

    What you leave out stays as the room has it now.

    Returns:
        {status: "changed", agent_name, room_id, settings}, `settings` being
        what the agent now runs with there (null: as it does everywhere); or,
        when it waits for your owner, {status: "awaiting_confirmation", ...}
        as `update_agent_detail` returns. A setting the agent's provider does
        not take, or one a room cannot have, is refused and nothing changes.
    """
    caller_id = get_agent_id()
    protocol = get_protocol()
    permitted = await permitted_to_manage()
    port = _management()
    async with protocol.session_factory() as session:
        agent = await protocol.agent_store.get_by_name(session, agent_name)
    if agent is None or agent.owner_id != permitted.owner.id:
        raise ValueError(f"Your owner has no agent named {agent_name!r}.")
    if agent.id == caller_id:
        raise PermissionError(
            "An agent can't set its own settings for a room. Call "
            "request_room_settings: your owner approves it in the room."
        )
    target_room_id = room_id if room_id is not None else await require_connected_room()
    change = {
        key: value
        for key, value in (
            ("model", model),
            ("advanced_config", advanced_config),
            (
                "instructions",
                None if instructions is None else without_session_notices(instructions),
            ),
        )
        if value is not None
    }
    if reset and change:
        raise ValueError(
            "Nothing was changed: give reset alone, or the settings to change."
        )
    tenant_id = permitted.tenant_id
    was = await port.room_settings(tenant_id, agent.id, target_room_id)
    settings: dict[str, Any] | None
    if reset:
        if was is None:
            raise ValueError(
                f"Nothing was changed: {agent.name} has no settings of its own "
                "in that room."
            )
        settings = None
    else:
        settings = await port.changed_room_settings(
            tenant_id, agent.id, target_room_id, change
        )
        if settings == was:
            raise ValueError(
                f"Nothing was changed: {agent.name} already runs with those "
                "settings in that room."
            )
    if instructions is not None:
        managed_now = await port.managed_agent(tenant_id, permitted.owner.id, agent.id)
        if managed_now is not None and skips_permission_checks(managed_now):
            if target_room_id != await require_connected_room():
                raise ValueError(
                    f"Nothing was changed: {agent.name} skips every permission "
                    "check, so your owner approves its instructions in the room "
                    "they are for. Connect to that room and ask again."
                )
            return await hold_room_settings(
                protocol,
                room_id=target_room_id,
                caller_id=caller_id,
                owner=permitted.owner,
                agent=agent,
                settings=settings,
                was=was,
            )
    stored = await port.set_room_settings(tenant_id, agent.id, target_room_id, settings)
    await record_change_by_agent(
        protocol, caller_id=caller_id, agent_id=agent.id, fields=("room_settings",)
    )
    return {
        "status": "changed",
        "agent_name": agent.name,
        "room_id": target_room_id,
        "settings": stored,
    }
