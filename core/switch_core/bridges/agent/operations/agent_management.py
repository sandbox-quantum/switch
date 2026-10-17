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
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from switch_core.bridges.agent.agent_change_requests import (
    hold_new_agent,
    new_agent_fields_to_confirm,
    record_new_agent_by_agent,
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
    NewManagedAgent,
)
from switch_core.bridges.agent.registration_bootstrap import acting_owner_id
from switch_core.db.models import User, require_tenant_id
from switch_core.providers.registry import agent_provider, new_agent_auto_mode
from switch_core.tenant_context import current_tenant_id

AGENT_MANAGEMENT_OPERATIONS = "agent_management"

CAPABILITY_LABEL = "can manage agents"
TEMPLATES_ONLY = "templates_only"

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
    """`templates` is the saved templates the agent is limited to running,
    None when its capability is not narrowed."""

    tenant_id: str
    owner: User
    agent_id: str
    templates: list[str] | None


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
        templates = agent.manage_agents_templates
    tenant_id = require_tenant_id()
    if not _workspace_allowed(tenant_id):
        return WORKSPACE_NOT_ENABLED_MESSAGE
    return Permitted(
        tenant_id=tenant_id,
        owner=owner,
        agent_id=agent_id,
        templates=None if templates is None else [str(t) for t in templates],
    )


def refuse_managing_self(agent_id: str) -> None:
    """Refuse an agent changing itself: its settings, permissions and services
    are its owner's to change, never its own."""
    if agent_id == get_agent_id():
        raise PermissionError(
            "An agent can't change its own settings, permissions or services. "
            "Your owner changes them on your page in Switch Console."
        )


def templates_only(permitted: Permitted, what: str) -> str | None:
    """Why an agent limited to running saved templates may not do `what`;
    None when its capability is not narrowed."""
    if permitted.templates is None:
        return None
    return (
        f"Your owner allows you to create agents only by running the saved "
        f"templates they chose for you, so you cannot {what}. Run one of those "
        f"templates with run_template instead ({TEMPLATES_ONLY})."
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
            ones. Null for the provider's default: on for every provider but
            two. OpenCode's auto mode has no review and runs every command
            without asking, so a new OpenCode agent asks its owner before
            each action; pass true for OpenCode only when the person asks for
            that after being told commands will then run unreviewed. Cursor's
            ACP interface has no auto mode, so Cursor defaults to false.
            False with `auto_approve` also false asks for every action.
        auto_approve: Bypass permissions: the agent runs every tool without
            any permission check, and this overrides `auto_mode`. Defaults to
            true for Cursor, which has no automatic review over ACP, and false
            for other providers; an explicit false, or an explicit
            `auto_mode=false`, keeps it off. Unsafe elsewhere; set it only when
            the person explicitly asks for bypass. Either way, bypass waits for
            your owner to confirm it, so say so in a Cursor agent's proposal,
            and pass false if the person wants it to ask instead.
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
    refusal = templates_only(permitted, "create an agent directly")
    if refusal is not None:
        raise PermissionError(f"Nothing was created: {refusal}")
    supports_auto_mode = agent_provider(provider).supports_auto_mode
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
        instructions=instructions,
        directory=directory,
        auto_mode=new_agent_auto_mode(provider) if auto_mode is None else auto_mode,
        auto_approve=(
            (not supports_auto_mode and auto_mode is None)
            if auto_approve is None
            else auto_approve
        ),
        isolation="shared",
        start=start,
        created_by_agent_id=permitted.agent_id,
    )
    placement = await port.check_new_agent(
        permitted.tenant_id, permitted.owner.id, spec
    )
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
        auto_approve, directory, machine, desired_state, created_by_agent_id,
        actual, revision}.
        `auto_mode` is whether the provider's automatic review decides which
        actions need a person's approval. `auto_approve` is bypass: it runs
        every tool without asking anyone, whatever `auto_mode` says.
        `created_by_agent_id` is the agent that created it (you, for one you
        may `delete_agent`), null when a person did.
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
async def delete_agent(agent_id: str) -> dict[str, Any]:
    """Delete a managed agent you created, for good.

    Requires the "can manage agents" capability. Only an agent you created
    yourself (with `create_agent`, or by running a template or document) can
    be deleted this way: `list_managed_agents` shows yours with your id as
    `created_by_agent_id`. Its machine stops it, it leaves every room, and its
    name is free again; this cannot be undone, so confirm with the person
    asking first. Deleting one also makes room under your owner's limits on
    how many agents agents may keep.

    Args:
        agent_id: The agent's `agent_id` from `list_managed_agents`.

    Returns:
        {agent_id, name, deleted: true}.
    """
    permitted = await permitted_to_manage()
    managed = await _management().managed_agent(
        permitted.tenant_id, permitted.owner.id, agent_id
    )
    if managed is None:
        raise ValueError(
            f"Nothing was deleted: {agent_id} is not one of your owner's managed "
            "agents (not_found)."
        )
    if managed.get("created_by_agent_id") != permitted.agent_id:
        raise PermissionError(
            f"Nothing was deleted: {managed['name']} was not created by you, and "
            "an agent may delete only the agents it created. Ask your owner to "
            "delete it in Switch Console (not_yours)."
        )
    await get_protocol().delete_agent(agent_id=agent_id)
    return {"agent_id": agent_id, "name": managed["name"], "deleted": True}
