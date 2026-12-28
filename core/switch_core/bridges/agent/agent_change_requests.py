"""Changes an agent makes to its owner's other agents, and the ones the owner
has to confirm first.

An agent changes its owner's other agents through `update_agent_detail`
and, with "can manage agents", makes new ones through `create_agent`. Most of
that applies at once. A change that widens what another agent may do on its
own, or who may reach it, is held instead: turning its bypass mode or auto
mode on, setting the provider's own permission mode to bypass or to auto,
moving its working folder, machine or provider, opening who may address it,
or new instructions for an agent that skips every permission check once the
change is made; a new agent with bypass on or a folder other than its
machine's own workspace for it; and giving another agent its owner's
connection to a service (`set_agent_service`); and a rule letting more
people or agents talk to an agent (`request_agent_rule`), which an agent may
also ask for itself, as it may ask for settings of its own in one room
(`request_room_settings`) or everywhere (`request_own_settings`: its model,
advanced settings and instructions, never what it may do); and making a
version of a plug-in Switch hosts live (`request_plugin_version_live`),
which installs or changes a plug-in for the whole workspace and is held
under the plug-in's name (`plugin_target`), not an agent's. It is posted in the room the
asking agent is connected to, in the thread its turn there answers
(`turn_thread`), tagging the owner by their account on the room's platform
where they have one, or by name in a room on none that they are in
(`approver_in`), and kept in Postgres (`AgentRequests`) until the
owner confirms it there with `!agent-change <name> confirm`, or the notice's
Approve button where the platform draws one, within ten minutes. One nobody
answers in time is announced as expired by the lapse sweep
(`own_agent_change_lapses`) and stays, for its owner to reopen for another ten
minutes with `!agent-change <name> again` or the notice's Ask again button,
once Switch has checked it still makes sense. The notice is one message that
keeps its state: waiting, approved, dropped or expired. A prompt injected into
anything an agent reads can make it ask for one; only its owner can make it so. Nothing is held in a frozen or
archived room, which takes no command, and a confirmation makes nothing while
the owner, the asking agent or the agent it changes is suspended. A change in
the safer direction (bypass or auto mode off, any other permission mode, a
narrower addressing policy) applies at once, as do a person's own changes in
Switch Console or the gateway, which do not come through here.

Every change an agent makes to another agent, held or not, is written to the
audit log.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.suspension import owner_is_suspended
from switch_core.addressing import (
    ANY,
    AddressingPolicy,
    AddressingRule,
    parse_policy,
)
from switch_core.agent_display_name import agent_label_with_identifier
from switch_core.approver_mention import approver_in
from switch_core.bridges.agent.protocol.agent_core import VALID_AGENT_NAME_RE
from switch_core.bridges.agent.protocol.agent_detail import addressing_policy_for
from switch_core.bridges.agent.protocol.agent_management import (
    AgentManagementPort,
    CheckedPlacement,
    ManagedAgentChanges,
    NewManagedAgent,
)
from switch_core.bridges.agent.turn_asker import turn_thread
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import (
    AGENT_CHANGE_KEY,
    AGENT_CHANGE_SETTLED_KEY,
    AdminMessageType,
)
from switch_core.clients.agent_admin import (
    CHANGE_CONFIRM_SECONDS,
    AgentRequests,
    ChangeRequest,
)
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import Agent, User, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.skill_store import KeptCopyNotAttachable, SkillStore
from switch_core.db.tenant_lookup import tenants_with_agent_changes_lapsed
from switch_core.platform_access import administers_on_record
from switch_core.plugins.manifest import PluginError
from switch_core.room_read_only import read_only_state, require_postable
from switch_core.skill_access import can_read_skill
from switch_core.skills_service import (
    AttachAgentNotFound,
    AttachNotAgentOwner,
    SharedSkillChangedError,
    SkillNotReadable,
    attach_skill_for_user,
    notify_agent_skills_changed,
    nudge_after_commit,
    skill_attach_digest,
)
from switch_core.telemetry.attribution import attributed
from switch_core.tenant_context import no_tenant, tenant_scope
from switch_core.ui_spec import UI_CONTENT_KEY

if TYPE_CHECKING:
    from switch_core.bridges.agent.protocol.agent_core import AgentCore
    from switch_core.ownership import Fence, OwnedKind, Ownership
    from switch_core.plugins.packages import Brings, GoingLive, PluginPackages

logger = logging.getLogger(__name__)

CONFIRM_COMMAND = "agent-change"

# The advanced setting that sets a provider's own permission mode (Claude
# Code's `permissionMode`); the value of it that skips every check as
# `auto_approve` does, so it waits for the owner as `auto_approve` does; and
# the one that lets the provider's own review decide as `auto_mode` does, so
# it waits as turning `auto_mode` on does.
PERMISSION_MODE = "permissionMode"
BYPASS_PERMISSION_MODE = "bypassPermissions"
AUTO_PERMISSION_MODE = "auto"

# What a request to make a plug-in's version live is held, and answered,
# under: `plugin:<slug>`. No agent's name has a colon, so it never takes the
# place of a change waiting for an agent, the asking one included.
PLUGIN_TARGET_PREFIX = "plugin:"
PLUGIN_VERSION_LIVE = "plugin_version_live"

# How much of an agent's text the owner is shown in a request.
_SHOWN_CHARS = 200

# How many lines new instructions add or remove the owner is shown while
# the change waits, before "and N more".
_SHOWN_DIFF_LINES = 5

_CHANGE_MINUTES = int(CHANGE_CONFIRM_SECONDS // 60)

# How often the lapse sweep looks for a change nobody answered in time.
LAPSE_EVERY_SECONDS = 5.0
LAPSE_KIND = "agent_change_lapses"
LAPSE_KEY = "all"


def confirm_with(agent_name: str) -> str:
    """What the owner sends to confirm the change waiting for `agent_name`."""
    return f"!{CONFIRM_COMMAND} {agent_name} confirm"


def _card(nonce: str, buttons: Sequence[tuple[str, str, str]]) -> dict[str, Any]:
    """A `ui_spec` card of `buttons` (action, label, style), each carrying
    `nonce`, so a press answers only the request it was drawn for."""
    return {
        "root": "card",
        "elements": {
            "card": {"type": "Card", "props": {}, "children": ["actions"]},
            "actions": {
                "type": "Actions",
                "props": {},
                "children": [action for action, _label, _style in buttons],
            },
            **{
                action: {
                    "type": "Button",
                    "props": {
                        "id": action,
                        "label": label,
                        "style": style,
                        "value": nonce,
                    },
                    "children": [],
                }
                for action, label, style in buttons
            },
        },
    }


def notice_card(nonce: str) -> dict[str, Any]:
    """The Approve and Drop buttons under the notice while it waits. A press
    runs `!agent-change <agent> confirm|drop <nonce>` as the presser."""
    return _card(nonce, (("confirm", "Approve", "primary"), ("drop", "Drop", "danger")))


def again_card(nonce: str) -> dict[str, Any]:
    """The Ask again button on the notice once it expired. A press runs
    `!agent-change <agent> again <nonce>` as the presser."""
    return _card(nonce, (("again", "Ask again", "primary"),))


def plugin_target(slug: str) -> str:
    """What the request about plug-in `slug` is held under, and what its
    owner names to answer it: `!agent-change plugin:<slug> confirm`."""
    return f"{PLUGIN_TARGET_PREFIX}{slug}"


def _code(value: object) -> str:
    """`value` as a code span, where no platform resolves a mention or link."""
    return "`" + str(value).replace("`", "'") + "`"


def _on_off(value: bool) -> str:
    return "on" if value else "off"


def _shown(text: object) -> str:
    """`text` on one line, cut to what a request shows of it, as a code span:
    how every value an agent supplied is written into a request, so none of
    it can add a line the owner reads as Switch's."""
    line = " ".join(str(text).split())
    return _code(line if len(line) <= _SHOWN_CHARS else line[: _SHOWN_CHARS - 1] + "…")


def _shown_path(path: str) -> str:
    """Like `_shown`, but keeps the tail of long paths so the file name and
    extension stay visible."""
    line = " ".join(path.split())
    return _code(
        line if len(line) <= _SHOWN_CHARS else "…" + line[-(_SHOWN_CHARS - 1) :]
    )


def _format_resources(resources: Mapping[str, Any]) -> str:
    """Human-readable summary of a service grant's resource scope (avoiding raw Python dict repr)."""
    parts: list[str] = []
    for key, value in resources.items():
        if isinstance(value, (list, tuple)):
            parts.append(f"{key}: {', '.join(str(v) for v in value)}")
        else:
            parts.append(f"{key}: {value}")
    return "; ".join(parts)


def _serialize_managed_changes(changes: ManagedAgentChanges) -> dict[str, Any]:
    return {
        "provider": changes.provider,
        "model": changes.model,
        "advanced_config": changes.advanced_config,
        "instructions": changes.instructions,
        "auto_mode": changes.auto_mode,
        "auto_approve": changes.auto_approve,
        "directory": changes.directory,
        "isolation": changes.isolation,
        "machine": changes.machine,
        "desired_state": changes.desired_state,
    }


def _deserialize_managed_changes(data: Mapping[str, Any]) -> ManagedAgentChanges:
    return ManagedAgentChanges(
        provider=data.get("provider"),
        model=data.get("model"),
        advanced_config=data.get("advanced_config"),
        instructions=data.get("instructions"),
        auto_mode=data.get("auto_mode"),
        auto_approve=data.get("auto_approve"),
        directory=data.get("directory"),
        isolation=data.get("isolation"),
        machine=data.get("machine"),
        desired_state=data.get("desired_state"),
    )


def _serialize_new_agent(spec: NewManagedAgent) -> dict[str, Any]:
    return {
        "name": spec.name,
        "description": spec.description,
        "display_name": spec.display_name,
        "icon_url": spec.icon_url,
        "machine": spec.machine,
        "provider": spec.provider,
        "model": spec.model,
        "advanced_config": dict(spec.advanced_config),
        "instructions": spec.instructions,
        "directory": spec.directory,
        "auto_mode": spec.auto_mode,
        "auto_approve": spec.auto_approve,
        "isolation": spec.isolation,
        "start": spec.start,
        "skills": [dict(s) for s in spec.skills],
        "from_template": spec.from_template,
    }


def _deserialize_new_agent(data: Mapping[str, Any]) -> NewManagedAgent:
    return NewManagedAgent(
        name=str(data["name"]),
        description=str(data["description"]),
        display_name=data.get("display_name"),
        icon_url=data.get("icon_url"),
        machine=str(data["machine"]),
        provider=str(data["provider"]),
        model=data.get("model"),
        advanced_config=dict(data.get("advanced_config") or {}),
        instructions=str(data.get("instructions") or ""),
        directory=data.get("directory"),
        auto_mode=data.get("auto_mode"),
        auto_approve=bool(data.get("auto_approve", False)),
        isolation=str(data.get("isolation") or "shared"),
        start=bool(data.get("start", True)),
        skills=tuple(dict(s) for s in (data.get("skills") or ())),
        from_template=bool(data.get("from_template", False)),
    )


async def apply_change_request(protocol: AgentCore, request: ChangeRequest) -> None:
    """Apply a confirmed `ChangeRequest`, either via its in-memory callback
    (unit tests) or by dispatching its persisted JSON `action` payload (any pod)."""
    if request.apply is not None:
        await request.apply()
        return
    action = request.action
    if action is None:
        raise RuntimeError(
            f"Confirmed change request for {request.agent_name} carries no action"
        )
    kind = action.get("kind")
    tenant_id = str(action.get("tenant_id") or require_tenant_id())
    if kind == "service_grant":
        broker = protocol.service_broker
        if broker is None:
            raise ValueError("This Switch server has service connections turned off.")
        agent_id = str(action["agent_id"])
        service = str(action["service"])
        access = action.get("access")
        resources = dict(action.get("resources") or {})
        from switch_core.connections.broker import ServiceError
        from switch_core.db.session_scope import tenant_session
        from switch_core.gateway.known_agents import known_agent_for

        async with tenant_session(protocol.session_factory, tenant_id) as session:
            row = await session.get(Agent, agent_id)
            if row is None or row.owner_id != request.owner_id:
                raise ValueError(f"Agent not found: {agent_id}")
            if known_agent_for(row) is None:
                raise ValueError(
                    f"{row.name} runs on its own runtime, not one Switch starts, so "
                    "nothing would start its service tools. It cannot be given services."
                )
            try:
                _, warning = await broker.set_grant(
                    session,
                    agent=row,
                    actor_id=request.owner_id,
                    service=service,
                    access=access,  # type: ignore[arg-type]
                    tool_mode=None,
                    tools=None,
                    resources=resources,
                )
            except ServiceError as error:
                raise ValueError(error.message) from error
        if warning:
            logger.warning("Granting %s to agent %s: %s", service, agent_id, warning)
        return
    if kind == "skill_attach":
        await _apply_skill_attach(protocol, request, action, tenant_id=tenant_id)
        return
    if kind == "addressing_rule":
        await add_addressing_rule(
            protocol,
            agent_id=str(action["agent_id"]),
            owner_id=request.owner_id,
            rule=AddressingRule.model_validate(action["rule"]),
        )
        return
    if kind == PLUGIN_VERSION_LIVE:
        await _apply_plugin_version_live(protocol, request, action, tenant_id=tenant_id)
        return
    if kind == "room_settings":
        agent_id = str(action["agent_id"])
        async with protocol.session_factory() as session:
            target = await protocol.agent_store.get(session, agent_id)
        if target is None or target.owner_id != request.owner_id:
            raise ValueError(f"Agent not found: {agent_id}")
        await _room_settings_port(protocol).set_room_settings(
            tenant_id, agent_id, str(action["room_id"]), action["settings"]
        )
        return
    if kind == "agent_change":
        agent_id = str(action["agent_id"])
        changes_data = action.get("changes")
        addressing = action.get("addressing")
        async with protocol.session_factory() as session:
            target = await protocol.agent_store.get(session, agent_id)
        if target is None or target.owner_id != request.owner_id:
            raise ValueError(f"Agent not found: {agent_id}")
        if changes_data is not None:
            from switch_core.bridges.agent.operations.agent_management import (
                management_port,
            )

            port = management_port()
            if port is None:
                raise RuntimeError("A managed change was held with no agent management")
            await port.update_managed_agent(
                tenant_id,
                request.owner_id,
                agent_id,
                _deserialize_managed_changes(changes_data),
                protocol,
            )
        if addressing is not None:
            async with protocol.session_factory() as session:
                await protocol.agent_store.update(
                    session,
                    agent_id,
                    addressing_policy=addressing_policy_for(str(addressing)),
                )
                await session.commit()
        return
    if kind == "new_agent":
        from switch_core.bridges.agent.operations.agent_management import (
            management_port,
        )

        spec = _deserialize_new_agent(action["spec"])
        if not VALID_AGENT_NAME_RE.match(spec.name):
            raise ValueError(
                f"Nothing was created: {spec.name!r} is not an agent name: use "
                "lowercase letters, digits, '.', '-' and '_', starting with a "
                "letter or digit."
            )
        async with protocol.session_factory() as session:
            if await protocol.agent_store.get_by_name_insensitive(session, spec.name):
                raise ValueError(
                    f"Nothing was created: an agent named '{spec.name}' already exists."
                )
        port = management_port()
        if port is None:
            raise RuntimeError("A new-agent request was held with no agent management")
        await port.create_agent(
            tenant_id,
            request.owner_id,
            spec,
            protocol,
        )
        return
    raise RuntimeError(f"Unknown confirmed change request action kind: {kind!r}")


def _room_settings_port(protocol: AgentCore) -> AgentManagementPort:
    """Agent management, which keeps an agent's settings for one room.

    Raises ValueError, said to the owner, when it is turned off."""
    port = protocol.management_port() if protocol.management_port is not None else None
    if port is None:
        raise ValueError("Nothing was changed: agent management is turned off here.")
    return port


def room_settings_lines(settings: Mapping[str, Any] | None) -> tuple[str, ...]:
    """What an agent runs with in one room, a line per setting, as a person
    is shown it; `settings` None is none of its own there."""
    if not settings:
        return ("no settings of its own in this room: it runs as it does everywhere",)
    lines = []
    if settings.get("model"):
        lines.append(f"model {_shown(settings['model'])}")
    if settings.get("advanced_config"):
        lines.append(_advanced_line(settings["advanced_config"]))
    if settings.get("instructions"):
        lines.append(_room_instructions_line(settings["instructions"]))
    return tuple(lines)


def _room_instructions_line(instructions: str) -> str:
    return f"instructions added for this room {_shown(instructions)}"


# The last line of a request for an agent's settings in one room.
_ONLY_IN_THIS_ROOM = "only in this room; its settings everywhere else stay as they are"


async def add_addressing_rule(
    protocol: AgentCore, *, agent_id: str, owner_id: str, rule: AddressingRule
) -> None:
    """Add `rule` to the rules the agent `agent_id` has now, keeping every
    one of them; a rule it already has is not added twice.

    Raises ValueError when the agent is no longer `owner_id`'s, or answers
    anyone already: a rule there would shut out everyone it does not name."""
    async with protocol.session_factory() as session:
        target = await protocol.agent_store.get(session, agent_id)
        if target is None or target.owner_id != owner_id:
            raise ValueError(f"Agent not found: {agent_id}")
        policy = parse_policy(target.addressing_policy)
        if policy.is_open():
            raise ValueError(
                f"Nothing was changed: anyone in {target.name}'s rooms can "
                "already talk to it."
            )
        if rule in policy.rules:
            return
        await protocol.agent_store.update(
            session,
            agent_id,
            addressing_policy=AddressingPolicy(
                rules=[*policy.rules, rule]
            ).model_dump(),
        )
        await session.commit()


def changed_fields(changes: ManagedAgentChanges) -> tuple[str, ...]:
    """Every field `changes` sets, in a stable order."""
    fields = list(changes.definition_changes())
    if changes.machine is not None:
        fields.append("machine")
    if changes.desired_state is not None:
        fields.append("desired_state")
    return tuple(fields)


def _permission_mode_widens(new: object, current: object) -> bool:
    """Whether the provider's permission mode going from `current` to `new`
    lets the agent do more on its own: to bypass from anything else, or to
    auto from anything but bypass or auto."""
    if new == BYPASS_PERMISSION_MODE:
        return current != BYPASS_PERMISSION_MODE
    if new == AUTO_PERMISSION_MODE:
        return current not in (AUTO_PERMISSION_MODE, BYPASS_PERMISSION_MODE)
    return False


def _bypasses_once_made(
    changes: ManagedAgentChanges, current: Mapping[str, Any]
) -> bool:
    """Whether the agent `current` shows skips every permission check once
    `changes` is made: bypass mode on, or the provider's permission mode set
    to bypass, whether it is so now or `changes` makes it so."""
    auto_approve = (
        current.get("auto_approve")
        if changes.auto_approve is None
        else changes.auto_approve
    )
    advanced = (
        current.get("advanced_config") or {}
        if changes.advanced_config is None
        else changes.advanced_config
    )
    return bool(auto_approve) or advanced.get(PERMISSION_MODE) == BYPASS_PERMISSION_MODE


def skips_permission_checks(current: Mapping[str, Any]) -> bool:
    """Whether the agent `current` shows (as
    `AgentManagementPort.managed_agent` does) skips every permission check:
    bypass mode on, or the provider's permission mode set to bypass."""
    return bool(current.get("auto_approve")) or (
        (current.get("advanced_config") or {}).get(PERMISSION_MODE)
        == BYPASS_PERMISSION_MODE
    )


def fields_to_confirm(
    changes: ManagedAgentChanges, current: Mapping[str, Any]
) -> tuple[str, ...]:
    """What in `changes` widens what the agent `current` shows (as
    `AgentManagementPort.managed_agent` does) may do on its own: bypass or
    auto mode turned on, the provider's permission mode set to bypass or to
    auto, a new working folder, machine or provider, or new instructions for
    an agent that skips every permission check once `changes` is made
    (`_bypasses_once_made`): what an agent with no checks is told to do, it
    does with nobody asked.

    Turning bypass or auto mode off, or any other permission mode, only
    narrows it, and a value it already has is no change. Instructions that
    land with bypass turned off steer an agent that asks again. A directory
    of "" puts the agent back in its machine's own workspace for it, which
    needs no confirmation."""
    machine = current.get("machine") or {}
    current_advanced = current.get("advanced_config") or {}
    held = []
    if changes.auto_approve and not current.get("auto_approve"):
        held.append("auto_approve")
    if changes.auto_mode and not current.get("auto_mode"):
        held.append("auto_mode")
    if changes.directory and changes.directory != current.get("directory"):
        held.append("directory")
    if changes.machine is not None and changes.machine not in (
        machine.get("id"),
        machine.get("name"),
    ):
        held.append("machine")
    if changes.provider is not None and changes.provider != current.get("provider"):
        held.append("provider")
    if changes.advanced_config is not None and _permission_mode_widens(
        changes.advanced_config.get(PERMISSION_MODE),
        current_advanced.get(PERMISSION_MODE),
    ):
        held.append("advanced_config")
    if changes.instructions is not None and _bypasses_once_made(changes, current):
        held.append("instructions")
    return tuple(held)


def _admits_owner_agents_everywhere(policy: AddressingPolicy) -> bool:
    return any(
        rule.rooms == ANY
        and rule.room_groups == ANY
        and (rule.owner_agents or rule.agents == ANY)
        for rule in policy.rules
    )


def addressing_widens(current: dict[str, Any] | None, choice: str) -> bool:
    """Whether setting an agent's addressing to `choice` (one of the choices
    `update_agent_detail` takes) could let someone address it whom its
    current policy (`current`, as stored) turns away.

    "anyone" opens it, unless it is open already. "owner_and_owner_agents"
    opens it to the owner's agents wherever its current policy does not
    already admit them everywhere. "owner_only" admits nobody but the owner,
    so it never opens it to anyone else."""
    policy = parse_policy(current)
    if policy.is_open():
        return False
    if choice == "anyone":
        return True
    if choice == "owner_and_owner_agents":
        return not _admits_owner_agents_everywhere(policy)
    return False


def _own_workspace(placement: CheckedPlacement, name: str) -> set[str]:
    """The folder the machine makes for an agent named `name`, written either
    way round, or nothing when the machine has not said where it keeps them."""
    if (
        placement.workspaces_dir is None
        or not VALID_AGENT_NAME_RE.match(name)
        or ".." in name
    ):
        return set()
    root = placement.workspaces_dir.rstrip("/\\")
    return {f"{root}/{name}", f"{root}\\{name}"}


def bypass_fields(
    auto_approve: bool, advanced_config: Mapping[str, Any]
) -> tuple[str, ...]:
    """Which ways of skipping every permission check a new agent asks for:
    bypass mode, and the provider's own permission mode set to bypass.

    Auto mode, and the provider's permission mode set to auto, are not among
    them: a new agent is made in auto mode unless it says otherwise, so
    neither waits for the owner when an agent is made."""
    held = []
    if auto_approve:
        held.append("auto_approve")
    if advanced_config.get(PERMISSION_MODE) == BYPASS_PERMISSION_MODE:
        held.append("advanced_config")
    return tuple(held)


def new_agent_fields_to_confirm(
    spec: NewManagedAgent, placement: CheckedPlacement
) -> tuple[str, ...]:
    """What makes a new agent wait for its owner: bypass mode, the provider's
    permission mode set to bypass (`bypass_fields`), or a folder other than
    its machine's own workspace for it."""
    held = bypass_fields(spec.auto_approve, spec.advanced_config)
    if spec.directory is not None and spec.directory not in _own_workspace(
        placement, spec.name
    ):
        held += ("directory",)
    return held


def _advanced_line(config: Mapping[str, Any]) -> str:
    if not config:
        return "advanced settings cleared"
    settings = ", ".join(f"{key}={value}" for key, value in config.items())
    return f"advanced settings {_shown(settings)}"


_ADDRESSING_SHOWN = {
    "owner_only": "only its owner",
    "owner_and_owner_agents": "its owner and the owner's agents",
    "anyone": "anyone",
}

# The fields whose value before the change the owner is shown ("was: …", or
# for instructions the lines the change adds and removes), and that must
# still hold it for a lapsed request to be reopened.
_BEFORE_FIELDS = (
    "auto_approve",
    "auto_mode",
    "directory",
    "machine",
    "provider",
    "instructions",
)


def _change_pairs(
    changes: ManagedAgentChanges | None, addressing: str | None
) -> tuple[tuple[str, str], ...]:
    """What `changes` and the new `addressing` do, a (field, line) per
    change, as the owner is shown it."""
    pairs: list[tuple[str, str]] = []
    if changes is not None:
        if changes.auto_approve is not None:
            pairs.append(
                (
                    "auto_approve",
                    f"bypass mode {_on_off(changes.auto_approve)}"
                    + (
                        ": every tool runs without asking anyone"
                        if changes.auto_approve
                        else ""
                    ),
                )
            )
        if changes.auto_mode is not None:
            pairs.append(("auto_mode", f"auto mode {_on_off(changes.auto_mode)}"))
        if changes.directory is not None:
            pairs.append(
                (
                    "directory",
                    f"working folder {_shown(changes.directory)}"
                    if changes.directory
                    else "working folder: its machine's own workspace for it",
                )
            )
        if changes.machine is not None:
            pairs.append(("machine", f"move to machine {_shown(changes.machine)}"))
        if changes.provider is not None:
            pairs.append(("provider", f"provider {_shown(changes.provider)}"))
        if changes.model is not None:
            pairs.append(
                (
                    "model",
                    f"model {_shown(changes.model)}"
                    if changes.model
                    else "model: the provider's default",
                )
            )
        if changes.advanced_config is not None:
            pairs.append(("advanced_config", _advanced_line(changes.advanced_config)))
        if changes.instructions is not None:
            pairs.append(
                ("instructions", f"instructions {_shown(changes.instructions)}")
            )
        if changes.isolation is not None:
            pairs.append(("isolation", f"isolation {_shown(changes.isolation)}"))
        if changes.desired_state is not None:
            pairs.append(
                ("desired_state", f"run state {_shown(changes.desired_state)}")
            )
    if addressing is not None:
        pairs.append(
            ("addressing", f"who may address it: {_ADDRESSING_SHOWN[addressing]}")
        )
    return tuple(pairs)


def capture_before(
    changes: ManagedAgentChanges | None,
    managed: Mapping[str, Any] | None,
    addressing: str | None,
    policy: dict[str, Any] | None,
) -> dict[str, Any]:
    """The values `changes` and the new `addressing` replace on an agent that
    `managed` (as `AgentManagementPort.managed_agent` shows it) and its
    stored addressing `policy` describe now."""
    before: dict[str, Any] = {}
    if changes is not None:
        if managed is None:
            raise ValueError("A managed change needs the agent as it is now")
        for field in _BEFORE_FIELDS:
            if getattr(changes, field) is None:
                continue
            value = managed.get(field)
            if field == "machine" and value is not None:
                value = {"id": value["id"], "name": value["name"]}
            before[field] = value
    if addressing is not None:
        before["addressing"] = policy
    return before


def _addressing_was(policy: dict[str, Any] | None) -> str:
    for choice, shown in _ADDRESSING_SHOWN.items():
        if addressing_policy_for(choice) == policy:
            return shown
    return "rules of its own"


def _was(field: str, value: Any) -> str:
    if field in ("auto_approve", "auto_mode"):
        return _on_off(bool(value))
    if field == "directory":
        return _shown(value) if value else "its machine's own workspace for it"
    if field == "machine":
        return _shown(value["name"]) if value else "none"
    if field == "provider":
        return _shown(value) if value else "none"
    if field == "addressing":
        return _addressing_was(value)
    raise ValueError(f"No earlier value is shown for {field!r}")


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _instructions_diff(was: str, new: str, what: str) -> tuple[str, ...]:
    """What instructions `new` change in `was`, as the owner is shown it while
    the change waits: how many lines are added and removed, then the first
    `_SHOWN_DIFF_LINES` of them, each quoted as `_shown` quotes all agent
    text, and how many more there are. `what` names the instructions
    ("instructions", or the ones for one room). Blank lines and spacing are
    not counted as changes: a quoted line shows neither."""
    before = [" ".join(line.split()) for line in was.splitlines() if line.strip()]
    after = [" ".join(line.split()) for line in new.splitlines() if line.strip()]
    changed: list[str] = []
    added = removed = 0
    matcher = difflib.SequenceMatcher(a=before, b=after, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
            changed.extend(f"removed {_shown(line)}" for line in before[i1:i2])
        if tag in ("replace", "insert"):
            added += j2 - j1
            changed.extend(f"added {_shown(line)}" for line in after[j1:j2])
    if not changed:
        return (f"{what}: no line changes, only blank lines or spacing",)
    more = len(changed) - _SHOWN_DIFF_LINES
    return (
        f"{what}: {_plural(added, 'line')} added, {removed} removed",
        *changed[:_SHOWN_DIFF_LINES],
        *((f"and {more} more",) if more > 0 else ()),
    )


async def with_instructions_now(
    protocol: AgentCore,
    agent_id: str,
    changes: ManagedAgentChanges | None,
    managed: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """`managed` (the agent as `AgentManagementPort.managed_agent` shows it)
    with its instructions now, where `changes` replaces them, for
    `capture_before`: the agent as agents are shown it leaves them out."""
    if managed is None or changes is None or changes.instructions is None:
        return managed
    async with protocol.session_factory() as session:
        row = await AgentDefinitionStore().get_for_agent(
            session, require_tenant_id(), agent_id
        )
    now = row.definition.get("instructions") if row is not None else None
    return {**managed, "instructions": now or ""}


def _room_settings_waiting_lines(
    request: ChangeRequest, action: Mapping[str, Any]
) -> tuple[str, ...]:
    """A request for an agent's settings in one room, with its instructions
    there shown as the lines they add and remove compared with the ones the
    agent has in that room now (`was`), where they change."""
    settings, was = action.get("settings"), action.get("was")
    new = (settings or {}).get("instructions") or ""
    old = (was or {}).get("instructions") or ""
    if new == old:
        return request.summary
    kept = [
        line
        for line in room_settings_lines(settings)
        if not new or line != _room_instructions_line(new)
    ]
    return (
        *kept,
        *_instructions_diff(old, new, "instructions for this room"),
        _ONLY_IN_THIS_ROOM,
    )


def _waiting_lines(request: ChangeRequest) -> tuple[str, ...]:
    """The request's lines with what each change replaces, where it says."""
    return _change_lines(request, was=True)


def settled_lines(request: ChangeRequest) -> tuple[str, ...]:
    """The request's lines once it is answered or expired: new instructions
    still read as the lines they add and remove, not as the start of the
    whole text cut short, but no other change says what it replaced."""
    return _change_lines(request, was=False)


def _change_lines(request: ChangeRequest, *, was: bool) -> tuple[str, ...]:
    action = request.action
    if action is not None and action.get("kind") == "room_settings":
        return _room_settings_waiting_lines(request, action)
    if not request.before:
        return request.summary
    if action is None or action.get("kind") != "agent_change":
        raise RuntimeError(
            f"The change to {request.agent_name} records earlier values but "
            "no agent change to show them on"
        )
    changes = (
        _deserialize_managed_changes(action["changes"])
        if action.get("changes") is not None
        else None
    )
    lines: list[str] = []
    for field, line in _change_pairs(changes, action.get("addressing")):
        if field not in request.before:
            lines.append(line)
        elif field == "instructions":
            assert changes is not None and changes.instructions is not None
            lines.extend(
                _instructions_diff(
                    request.before[field] or "", changes.instructions, "instructions"
                )
            )
        elif was:
            lines.append(f"{line} (was: {_was(field, request.before[field])})")
        else:
            lines.append(line)
    return tuple(lines)


def _heading(request: ChangeRequest, *, past: bool) -> str:
    return (
        f"🛠️ **{request.requested_by_label}** "
        f"{'wanted' if past else 'wants'} to {request.asks_to}"
    )


def _bullets(lines: Sequence[str]) -> str:
    return "".join(f"- {line}\n" for line in lines)


def waiting_text(request: ChangeRequest, owner: str) -> str:
    """The notice while it waits, where the platform draws its Approve and
    Drop buttons and its expiry beside them. `owner` is how it names the
    owner: tagged when it is first posted (`Approver.tagged`), by name in
    an edit, which notifies nobody again."""
    return (
        f"{_heading(request, past=False)}\n\n{_bullets(_waiting_lines(request))}\n"
        f"Only {owner} can approve"
    )


def owner_can_reply(request: ChangeRequest, owner: str) -> str:
    """What the owner, named `owner`, types to answer `request` while it
    waits, and by when."""
    return (
        f"{owner} can reply `{confirm_with(request.agent_name)}` or "
        f"`… drop` within {_CHANGE_MINUTES} minutes."
    )


def typed_text(request: ChangeRequest, owner: str) -> str:
    """The notice while it waits, as text that says what to type: the room
    message itself, read by agents and on every platform that draws no
    buttons. `owner` as for `waiting_text`."""
    return (
        f"{_heading(request, past=False)}\n\n{_bullets(_waiting_lines(request))}\n"
        + owner_can_reply(request, owner)
    )


def ended_text(request: ChangeRequest, result: str) -> str:
    """The notice once it is decided: what was asked, and `result`."""
    return (
        f"{_heading(request, past=False)}\n\n{_bullets(settled_lines(request))}\n"
        f"{result}"
    )


def expired_text(request: ChangeRequest) -> str:
    """The notice once nobody answered it in time, above its Ask again."""
    return (
        f"{_heading(request, past=True)}\n\n{_bullets(settled_lines(request))}\n"
        "⌛ **Expired** · nothing changed\n\n"
        f"Ask again reopens this request for {_CHANGE_MINUTES} minutes. Only "
        f"{request.owner_name} can press it."
    )


def made_result(request: ChangeRequest, approver: str) -> str:
    """The result line of a request its owner approved and Switch made."""
    kind = (request.action or {}).get("kind")
    if request.agent_id is None:
        made = "was created"
    elif kind == "service_grant":
        made = "was given access"
    elif kind == "skill_attach":
        made = "has the skill attached"
    elif kind == "addressing_rule":
        made = "has the new rule"
    elif kind == "room_settings":
        made = "runs with these settings in this room"
    elif kind == PLUGIN_VERSION_LIVE:
        action = request.action or {}
        return (
            f"✅ **Approved by {approver}** · version {action['version']} of "
            f"plug-in {_code(action['slug'])} is live"
        )
    else:
        made = "was changed"
    return f"✅ **Approved by {approver}** · {request.agent_name} {made}"


def settled_extra(
    request: ChangeRequest,
    *,
    state: str,
    text: str,
    brief: str,
    expires_at: datetime | None,
) -> dict[str, object] | None:
    """What rides on a message that moves the request's notice to `state`
    (waiting, expired, or how it ended), showing `text`, so the notice can be
    edited to it; None when no notice was recorded for it. `brief` stands for
    the message where the notice draws its buttons, so it names no command."""
    if request.notice_event_id is None:
        return None
    settled: dict[str, object] = {
        "notice_event_id": request.notice_event_id,
        "agent": request.agent_name,
        "nonce": request.nonce,
        "state": state,
        "text": text,
        "brief": brief,
    }
    if expires_at is not None:
        settled["expires_at"] = int(expires_at.timestamp())
    return {AGENT_CHANGE_SETTLED_KEY: settled}


def _new_agent_lines(
    spec: NewManagedAgent, placement: CheckedPlacement
) -> tuple[str, ...]:
    lines = [
        f"on machine {_shown(placement.machine_name)}, run by {_shown(spec.provider)}",
    ]
    if spec.auto_approve:
        lines.append("bypass mode on: every tool runs without asking anyone")
    if spec.directory is not None:
        lines.append(f"working folder {_shown(spec.directory)}")
    if spec.advanced_config:
        lines.append(_advanced_line(spec.advanced_config))
    lines.append("started at once" if spec.start else "created stopped")
    return tuple(lines)


def _requests(protocol: AgentCore) -> AgentRequests:
    if protocol.agent_requests is None:
        raise RuntimeError(
            "Requests for an owner to confirm are not available: the process "
            "wiring did not set them up"
        )
    return protocol.agent_requests


class AskedIn(NamedTuple):
    """Where an agent asks: the asking agent, the transport id of the room,
    the thread its turn under way there answers (`turn_thread`; None for the
    room's root) and the platform bridging the room, if any."""

    caller: Agent
    transport_room_id: str
    thread_root_id: str | None
    bridge_id: str | None


async def _caller_and_room(
    protocol: AgentCore, caller_id: str, room_id: str
) -> AskedIn:
    """Where the agent `caller_id` asks, in `room_id`.

    Raises `RoomReadOnly` for a frozen or archived room: it takes no
    command, so the owner could never confirm a request held there."""
    async with protocol.session_factory() as session:
        caller = await protocol.agent_store.get(session, caller_id)
        room = await protocol.room_store.get(session, room_id)
        if caller is None:
            raise ValueError(f"Unknown agent: {caller_id}")
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        require_postable(room)
        thread_root_id = await turn_thread(session, caller, room_id)
    return AskedIn(caller, room.transport_room_id, thread_root_id, room.bridge_id)


async def suspension_refusal(
    session: AsyncSession, request: ChangeRequest
) -> str | None:
    """Why `request` can no longer be made, or None: the owner confirming
    it, the agent that asked for it, or the agent it changes is suspended
    (`accounts/suspension.py`)."""
    if await owner_is_suspended(session, request.owner_id):
        return "Your account is suspended"
    if (
        await session.scalar(
            select(Agent.suspended_at).where(Agent.id == request.requested_by_id)
        )
        is not None
    ):
        return f"{_code(request.requested_by)}, which asked for it, is suspended"
    if (
        request.agent_id is not None
        and await session.scalar(
            select(Agent.suspended_at).where(Agent.id == request.agent_id)
        )
        is not None
    ):
        return f"{_code(request.agent_name)} is suspended"
    return None


async def owner_of(protocol: AgentCore, agent_id: str) -> User:
    """The person who owns the agent `agent_id`."""
    async with protocol.session_factory() as session:
        agent = await protocol.agent_store.get(session, agent_id)
        owner = (
            await session.get(User, agent.owner_id)
            if agent is not None and agent.owner_id is not None
            else None
        )
    if owner is None:
        raise ValueError(f"Agent {agent_id} has no owner to confirm a change")
    return owner


async def current_addressing(
    protocol: AgentCore, agent_id: str
) -> dict[str, Any] | None:
    """The addressing policy the agent `agent_id` has stored now."""
    async with protocol.session_factory() as session:
        agent = await protocol.agent_store.get(session, agent_id)
    if agent is None:
        raise ValueError(f"Agent not found: {agent_id}")
    return agent.addressing_policy


async def hold_change(
    protocol: AgentCore,
    port: AgentManagementPort | None,
    *,
    room_id: str,
    caller_id: str,
    owner: User,
    agent_id: str,
    changes: ManagedAgentChanges | None,
    addressing: str | None,
    managed_now: Mapping[str, Any] | None,
    policy_now: dict[str, Any] | None,
    confirming: Sequence[str],
) -> dict[str, Any]:
    """Hold, for its owner to confirm in `room_id`, the managed `changes` to
    the agent `agent_id` and its new `addressing`, either of which may be
    None, and return what the asking agent is told. Every managed change in
    the call is held together: a provider and its model, or a machine and the
    run state, only make sense as one. `managed_now` and `policy_now` are the
    agent as it is (`capture_before`).

    Raises `ChangeAlreadyWaiting` while another change to the agent waits."""
    tenant_id = require_tenant_id()
    asked = await _caller_and_room(protocol, caller_id, room_id)
    caller = asked.caller
    async with protocol.session_factory() as session:
        target = await protocol.agent_store.get(session, agent_id)
    if target is None:
        raise ValueError(f"Agent not found: {agent_id}")
    if changes is not None and port is None:
        raise RuntimeError("A managed change was held with no agent management")

    async def apply() -> None:
        if changes is not None:
            assert port is not None
            await port.update_managed_agent(
                tenant_id, owner.id, agent_id, changes, protocol
            )
        if addressing is not None:
            async with protocol.session_factory() as session:
                await protocol.agent_store.update(
                    session,
                    agent_id,
                    addressing_policy=addressing_policy_for(addressing),
                )
                await session.commit()

    fields = changed_fields(changes) if changes is not None else ()
    if addressing is not None:
        fields += ("addressing",)
    return await _hold(
        protocol,
        room_id=room_id,
        asked=asked,
        confirming=confirming,
        request=ChangeRequest(
            requested_by_id=caller.id,
            requested_by=caller.name,
            requested_by_label=agent_label_with_identifier(
                caller.display_name, caller.name
            ),
            owner_id=owner.id,
            owner_name=owner.name,
            agent_name=target.name,
            agent_id=agent_id,
            asks_to=(
                "change its own settings everywhere"
                if caller.id == agent_id
                else "change "
                f"**{agent_label_with_identifier(target.display_name, target.name)}**"
            ),
            fields=fields,
            summary=tuple(line for _field, line in _change_pairs(changes, addressing)),
            before=capture_before(
                changes,
                await with_instructions_now(protocol, agent_id, changes, managed_now),
                addressing,
                policy_now,
            ),
            apply=apply,
            action={
                "kind": "agent_change",
                "tenant_id": tenant_id,
                "agent_id": agent_id,
                "changes": (
                    _serialize_managed_changes(changes) if changes is not None else None
                ),
                "addressing": addressing,
            },
        ),
    )


async def hold_new_agent(
    protocol: AgentCore,
    port: AgentManagementPort,
    *,
    room_id: str,
    caller_id: str,
    owner: User,
    spec: NewManagedAgent,
    placement: CheckedPlacement,
    confirming: Sequence[str],
) -> dict[str, Any]:
    """Hold a new agent for its owner to confirm in `room_id`, on the machine
    `placement` checked, and return what the asking agent is told."""
    tenant_id = require_tenant_id()
    if not VALID_AGENT_NAME_RE.match(spec.name):
        raise ValueError(
            f"Nothing was created: {spec.name!r} is not an agent name: use "
            "lowercase letters, digits, '.', '-' and '_', starting with a "
            "letter or digit."
        )
    asked = await _caller_and_room(protocol, caller_id, room_id)
    caller = asked.caller
    async with protocol.session_factory() as session:
        if await protocol.agent_store.get_by_name_insensitive(session, spec.name):
            raise ValueError(
                f"Nothing was created: an agent named '{spec.name}' already exists."
            )
    # The machine as checked, by id, so its name cannot come to mean another.
    pinned = replace(spec, machine=placement.machine_id)

    async def apply() -> None:
        await port.create_agent(tenant_id, owner.id, pinned, protocol)

    result = await _hold(
        protocol,
        room_id=room_id,
        asked=asked,
        confirming=confirming,
        request=ChangeRequest(
            requested_by_id=caller.id,
            requested_by=caller.name,
            requested_by_label=agent_label_with_identifier(
                caller.display_name, caller.name
            ),
            owner_id=owner.id,
            owner_name=owner.name,
            agent_name=spec.name,
            agent_id=None,
            asks_to=f"create the agent {_shown(spec.name)}",
            fields=("new_agent", *confirming),
            summary=_new_agent_lines(spec, placement),
            before={},
            apply=apply,
            action={
                "kind": "new_agent",
                "tenant_id": tenant_id,
                "spec": _serialize_new_agent(pinned),
            },
        ),
    )
    return {
        **result,
        "machine": {"id": placement.machine_id, "name": placement.machine_name},
    }


async def hold_service_grant(
    protocol: AgentCore,
    *,
    room_id: str,
    caller_id: str,
    owner: User,
    agent: Agent,
    service: str,
    access: str | None,
    resources: Mapping[str, Any],
    apply: Callable[[], Awaitable[None]],
) -> dict[str, Any]:
    """Hold, for its owner to confirm in `room_id`, giving `agent` the
    owner's own connection to `service`, which `apply` makes, and return
    what the asking agent is told."""
    asked = await _caller_and_room(protocol, caller_id, room_id)
    caller = asked.caller
    summary = [
        f"use {owner.name}'s {_shown(service)} connection, "
        f"access {_shown(access or 'default')}"
    ]
    if resources:
        summary.append(f"reaching {_shown(_format_resources(resources))}")
    return await _hold(
        protocol,
        room_id=room_id,
        asked=asked,
        confirming=("service",),
        request=ChangeRequest(
            requested_by_id=caller.id,
            requested_by=caller.name,
            requested_by_label=agent_label_with_identifier(
                caller.display_name, caller.name
            ),
            owner_id=owner.id,
            owner_name=owner.name,
            agent_name=agent.name,
            agent_id=agent.id,
            asks_to=(
                "use a service itself"
                if caller.id == agent.id
                else "give "
                f"**{agent_label_with_identifier(agent.display_name, agent.name)}** "
                "access to a service"
            ),
            fields=("service",),
            summary=tuple(summary),
            before={},
            apply=apply,
            action={
                "kind": "service_grant",
                "tenant_id": require_tenant_id(),
                "agent_id": agent.id,
                "service": service,
                "access": access,
                "resources": dict(resources),
            },
        ),
    )


async def _apply_skill_attach(
    protocol: AgentCore,
    request: ChangeRequest,
    action: Mapping[str, Any],
    *,
    tenant_id: str,
) -> None:
    """Confirm and apply a held shared-skill attachment after re-checking
    ownership, readability, attachment state, and the extra-files digest."""
    agent_id = str(action["agent_id"])
    skill_id = str(action["skill_id"])
    expected_digest = str(action["attach_digest"])
    expected_files = [str(p) for p in (action.get("files") or ())]
    skill_store = SkillStore()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        target = await protocol.agent_store.get(session, agent_id)
        if target is None or target.owner_id != request.owner_id:
            raise ValueError(
                f"{_code(request.agent_name)} is no longer {request.owner_name}'s "
                "agent; nothing was changed."
            )
        try:
            with attributed("agent", person=None):
                skill, added = await attach_skill_for_user(
                    session,
                    user_id=request.owner_id,
                    agent_id=agent_id,
                    skill_id=skill_id,
                    attached_by_kind="agent",
                    telemetry=protocol.telemetry,
                    store=skill_store,
                    expected_digest=expected_digest,
                )
        except AttachAgentNotFound as exc:
            raise ValueError(
                f"Agent {_code(request.agent_name)} was not found; nothing was changed."
            ) from exc
        except AttachNotAgentOwner as exc:
            raise ValueError(
                f"{_code(request.agent_name)} is no longer {request.owner_name}'s "
                "agent; nothing was changed."
            ) from exc
        except SkillNotReadable as exc:
            raise ValueError(
                "This skill is no longer available to attach; nothing was changed."
            ) from exc
        except (KeptCopyNotAttachable, SharedSkillChangedError) as exc:
            raise ValueError(str(exc)) from exc

        if not added:
            raise ValueError(
                f"{_code(target.name)} already has {_shown(skill.slug)} attached; "
                "nothing was changed."
            )

        revisions = await notify_agent_skills_changed(session, [target.id])
        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=request.owner_id,
            action=AuditAction.SKILL_ATTACHED_BY_AGENT,
            target_type="skill",
            target_id=skill.id,
            details={
                "actor_agent_id": request.requested_by_id,
                "actor_agent_name": str(
                    action.get("actor_agent_name") or request.requested_by
                ),
                "target_agent_id": target.id,
                "target_agent_name": target.name,
                "slug": skill.slug,
                "skill_owner_id": skill.owner_id,
                "confirmed": True,
                "files": expected_files,
            },
        )
        await session.commit()
    if revisions:
        nudge_after_commit(revisions, tenant_id=tenant_id)


async def hold_skill_attach(
    protocol: AgentCore,
    *,
    room_id: str,
    caller_id: str,
    owner: User,
    agent: Agent,
    skill_id: str,
    skill_slug: str,
    skill_title: str,
    skill_owner_label: str,
    has_scripts: bool,
    files: Sequence[str],
    attach_digest: str,
    url: str | None,
    warning: str | None = None,
) -> dict[str, Any]:
    """Hold, for its owner to confirm in `room_id`, attaching another member's
    shared skill that has files besides `SKILL.md` to `agent`."""
    asked = await _caller_and_room(protocol, caller_id, room_id)
    caller = asked.caller
    scripts_note = " (includes scripts)" if has_scripts else ""
    shown_owner = _shown(skill_owner_label)
    summary = [
        f"attach shared skill {_shown(skill_title or skill_slug)} "
        f"({_shown(skill_slug)}), shared by {shown_owner}{scripts_note} "
        "(title and file names are another member's text)",
        f"files besides SKILL.md: {', '.join(_shown_path(p) for p in files)}",
    ]
    if url is not None:
        summary.append(f"review at {url}")
    if warning is not None:
        summary.append(warning)
    summary.append(
        f"later changes {shown_owner} or their agents save, scripts included, reach "
        f"{_code(agent.name)} automatically"
    )
    return await _hold(
        protocol,
        room_id=room_id,
        asked=asked,
        confirming=("skill",),
        request=ChangeRequest(
            requested_by_id=caller.id,
            requested_by=caller.name,
            requested_by_label=agent_label_with_identifier(
                caller.display_name, caller.name
            ),
            owner_id=owner.id,
            owner_name=owner.name,
            agent_name=agent.name,
            agent_id=agent.id,
            asks_to=(
                "attach a shared skill to itself"
                if caller.id == agent.id
                else "attach a shared skill to "
                f"**{agent_label_with_identifier(agent.display_name, agent.name)}**"
            ),
            fields=("skill",),
            summary=tuple(summary),
            before={},
            apply=None,
            action={
                "kind": "skill_attach",
                "tenant_id": require_tenant_id(),
                "actor_agent_name": caller.display_name or caller.name,
                "agent_id": agent.id,
                "skill_id": skill_id,
                "files": list(files),
                "attach_digest": attach_digest,
            },
        ),
    )


async def hold_addressing_rule(
    protocol: AgentCore,
    *,
    room_id: str,
    caller_id: str,
    owner: User,
    agent: Agent,
    rule: AddressingRule,
    who: Sequence[str],
    where: str,
) -> dict[str, Any]:
    """Hold, for its owner to confirm in `room_id`, adding `rule` to who may
    talk to `agent`, and return what the asking agent is told. `who` names
    the people and agents it lets in (empty for anyone) and `where` says the
    rooms, both in words for the notice."""
    asked = await _caller_and_room(protocol, caller_id, room_id)
    caller = asked.caller
    itself = caller.id == agent.id
    label = agent_label_with_identifier(agent.display_name, agent.name)
    subjects = ", ".join(_shown(name) for name in who) if who else "anyone"
    return await _hold(
        protocol,
        room_id=room_id,
        asked=asked,
        confirming=("addressing_rule",),
        request=ChangeRequest(
            requested_by_id=caller.id,
            requested_by=caller.name,
            requested_by_label=agent_label_with_identifier(
                caller.display_name, caller.name
            ),
            owner_id=owner.id,
            owner_name=owner.name,
            agent_name=agent.name,
            agent_id=agent.id,
            asks_to=(
                "let more people or agents talk to it"
                if itself
                else f"let more people or agents talk to **{label}**"
            ),
            fields=("addressing_rule",),
            summary=(
                f"let {subjects} talk to it {where}",
                "its other rules stay as they are",
            ),
            before={},
            apply=None,
            action={
                "kind": "addressing_rule",
                "tenant_id": require_tenant_id(),
                "agent_id": agent.id,
                "rule": rule.model_dump(),
            },
        ),
    )


async def hold_room_settings(
    protocol: AgentCore,
    *,
    room_id: str,
    caller_id: str,
    owner: User,
    agent: Agent,
    settings: Mapping[str, Any] | None,
    was: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Hold, for its owner to confirm in `room_id`, `agent` running in that
    room with `settings` (None: as it does everywhere) in place of `was`, the
    ones it has there now, and return what the asking agent is told."""
    asked = await _caller_and_room(protocol, caller_id, room_id)
    caller = asked.caller
    label = agent_label_with_identifier(agent.display_name, agent.name)
    return await _hold(
        protocol,
        room_id=room_id,
        asked=asked,
        confirming=("room_settings",),
        request=ChangeRequest(
            requested_by_id=caller.id,
            requested_by=caller.name,
            requested_by_label=agent_label_with_identifier(
                caller.display_name, caller.name
            ),
            owner_id=owner.id,
            owner_name=owner.name,
            agent_name=agent.name,
            agent_id=agent.id,
            asks_to=(
                "change its own settings in this room"
                if caller.id == agent.id
                else f"change **{label}**'s settings in this room"
            ),
            fields=("room_settings",),
            summary=(
                *room_settings_lines(settings),
                _ONLY_IN_THIS_ROOM,
            ),
            before={},
            apply=None,
            action={
                "kind": "room_settings",
                "tenant_id": require_tenant_id(),
                "agent_id": agent.id,
                "room_id": room_id,
                "settings": dict(settings) if settings is not None else None,
                "was": dict(was) if was is not None else None,
            },
        ),
    )


def _packages(protocol: AgentCore) -> PluginPackages:
    """The packages of plug-ins Switch hosts.

    Raises ValueError, said to the owner, when plug-ins are not set up."""
    if protocol.plugin_packages is None or protocol.plugins is None:
        raise ValueError("Nothing was changed: plug-ins are not set up on this server.")
    return protocol.plugin_packages


def _names(names: Sequence[str]) -> str:
    return ", ".join(_shown(name) for name in names)


def _added_and_removed(what: str, new: Sequence[str], was: Sequence[str]) -> list[str]:
    added = [name for name in new if name not in was]
    removed = [name for name in was if name not in new]
    lines = []
    if added:
        lines.append(f"adds {what} {_names(added)}")
    if removed:
        lines.append(f"removes {what} {_names(removed)}")
    return lines


def _store_line(brings: Brings) -> str:
    if brings.kept:
        return "Switch keeps its items"
    if brings.store_url is not None:
        return f"its items are kept in its own store at {_shown(brings.store_url)}"
    return "it keeps no items"


def _screens_line(brings: Brings) -> str:
    return (
        "Switch hosts its screens"
        if brings.hosted
        else "its screens are not hosted by Switch"
    )


def plugin_change_lines(brings: Brings, installed: Brings | None) -> tuple[str, ...]:
    """What a version's manifest changes against the installed plug-in, a
    line per change, as the owner is shown it; against no plug-in
    (`installed` None), what it brings."""
    if installed is None:
        lines = [
            f"{what} {_names(names)}"
            for what, names in (
                ("item types", brings.item_types),
                ("room kinds", brings.room_kinds),
                ("actions", brings.actions),
            )
            if names
        ]
        return (*lines, _screens_line(brings), _store_line(brings))
    lines = [
        *_added_and_removed("item types", brings.item_types, installed.item_types),
        *_added_and_removed("room kinds", brings.room_kinds, installed.room_kinds),
        *_added_and_removed("actions", brings.actions, installed.actions),
    ]
    if brings.hosted != installed.hosted:
        lines.append(_screens_line(brings))
    if (brings.kept, brings.store_url) != (installed.kept, installed.store_url):
        lines.append(f"{_store_line(brings)} (was: {_store_line(installed)})")
    if not lines:
        lines.append(
            "its item types, room kinds, actions and store stay as they are; "
            "names, instructions or settings in its manifest may differ"
        )
    return tuple(lines)


def _plugin_live_lines(going: GoingLive) -> tuple[str, ...]:
    version = going.version
    lines = [
        f"version {version.version}, published by {_shown(version.published_by_name)}"
        + (f": {_shown(version.note)}" if version.note else ", with no note"),
        "installs the plug-in for the whole workspace: it is not installed yet"
        if going.installed is None
        else f"takes over from version {going.live_version}, the one live"
        if going.live_version is not None
        else "the plug-in is installed with no version live",
        *plugin_change_lines(going.brings, going.installed),
    ]
    had_store = going.installed is not None and (
        going.installed.kept or going.installed.store_url is not None
    )
    if going.brings.store_url is not None and not had_store:
        lines.append(
            "its store gets a secret, which is not shown in this room: an "
            "admin gets a new one from the plug-in's page in the dashboard"
        )
    return tuple(lines)


async def _plugin_live_refusal(
    session: AsyncSession,
    packages: PluginPackages,
    action: Mapping[str, Any],
) -> str | None:
    """Why the held request to make a plug-in's version live would no longer
    do what its owner was shown, or None: the version is gone, or the plug-in
    was installed, removed or given another live version since."""
    slug, version = str(action["slug"]), int(action["version"])
    try:
        going = await packages.going_live(session, slug, version)
    except PluginError as error:
        return error.message.rstrip(".")
    if (going.installed is not None, going.live_version) != (
        bool(action["installed_was"]),
        action["live_was"],
    ):
        return (
            f"plug-in {_code(slug)} has changed since this was asked for, so "
            "it would not do what you were shown"
        )
    return None


async def _apply_plugin_version_live(
    protocol: AgentCore,
    request: ChangeRequest,
    action: Mapping[str, Any],
    *,
    tenant_id: str,
) -> None:
    """Make the held version live once its owner confirmed, if the owner
    still administers the workspace and the plug-in is as they were shown
    it. A secret an install makes is not posted anywhere."""
    packages = _packages(protocol)
    slug, version = str(action["slug"]), int(action["version"])
    async with tenant_session(protocol.session_factory, tenant_id) as session:
        owner = await session.get(User, request.owner_id)
        if owner is None or not await administers_on_record(
            session,
            protocol.session_factory,
            protocol.user_store,
            owner,
            target_type="plugin",
            target_id=slug,
            details={"event": PLUGIN_VERSION_LIVE, "version": version},
        ):
            raise ValueError(
                f"Nothing was changed: {request.owner_name} no longer "
                "administers this workspace, and only a workspace admin makes "
                "a plug-in's version live."
            )
        stale = await _plugin_live_refusal(session, packages, action)
        if stale is not None:
            raise ValueError(f"Nothing was changed: {stale}. Ask the agent again.")
        try:
            await packages.make_live(session, slug, version, changed_by=owner.id)
        except PluginError as error:
            raise ValueError(f"Nothing was changed: {error.message}") from error
        await session.commit()
    assert protocol.plugins is not None
    protocol.plugins.written()


async def hold_plugin_version_live(
    protocol: AgentCore,
    *,
    room_id: str,
    caller_id: str,
    owner: User,
    going: GoingLive,
) -> dict[str, Any]:
    """Hold, for its owner to confirm in `room_id`, making the version
    `going` describes live, and return what the asking agent is told. It is
    held under the plug-in (`plugin_target`), so it waits beside any change
    to the asking agent itself."""
    asked = await _caller_and_room(protocol, caller_id, room_id)
    caller = asked.caller
    version = going.version
    result = await _hold(
        protocol,
        room_id=room_id,
        asked=asked,
        confirming=(PLUGIN_VERSION_LIVE,),
        request=ChangeRequest(
            requested_by_id=caller.id,
            requested_by=caller.name,
            requested_by_label=agent_label_with_identifier(
                caller.display_name, caller.name
            ),
            owner_id=owner.id,
            owner_name=owner.name,
            agent_name=plugin_target(version.slug),
            agent_id=caller.id,
            asks_to=(
                f"install plug-in {_code(version.slug)} for this workspace"
                if going.installed is None
                else f"make version {version.version} of plug-in "
                f"{_code(version.slug)} live"
            ),
            fields=(PLUGIN_VERSION_LIVE,),
            summary=_plugin_live_lines(going),
            before={},
            apply=None,
            action={
                "kind": PLUGIN_VERSION_LIVE,
                "tenant_id": require_tenant_id(),
                "slug": version.slug,
                "version": version.version,
                "installed_was": going.installed is not None,
                "live_was": going.live_version,
            },
        ),
    )
    return {**result, "plugin": version.slug, "version": version.version}


def _admin(protocol: AgentCore, tenant_id: str) -> SystemActor | None:
    """The tenant's admin actor, which posts Switch's notices."""
    return next(
        (
            client
            for client in protocol.client_lifecycle.get_by_type("admin", tenant_id)
            if isinstance(client, SystemActor)
        ),
        None,
    )


async def _hold(
    protocol: AgentCore,
    *,
    room_id: str,
    asked: AskedIn,
    confirming: Sequence[str],
    request: ChangeRequest,
) -> dict[str, Any]:
    """Hold `request`, and post its notice in the thread the asking agent's
    turn answers, tagging the owner by their account on the room's platform
    (`approver_in`)."""
    tenant_id = require_tenant_id()
    waiting = _requests(protocol)
    async with protocol.session_factory() as session:
        approver = await approver_in(
            session,
            request.owner_id,
            request.owner_name,
            asked.bridge_id,
            room_id=room_id,
        )
    request = replace(
        request,
        nonce=secrets.token_urlsafe(9),
        thread_root_id=asked.thread_root_id,
    )
    held = await waiting.hold_change_async(room_id, request)
    body = typed_text(request, approver.tagged)
    extra: dict[str, object] = {
        UI_CONTENT_KEY: notice_card(request.nonce),
        AGENT_CHANGE_KEY: {
            "agent": request.agent_name,
            "nonce": request.nonce,
            "owner_id": request.owner_id,
            "owner": request.owner_name,
            "text": waiting_text(request, approver.tagged),
            "expires_at": int(held.expires_at.timestamp()),
        },
        **approver.content(body),
    }
    if held.replaced is not None:
        extra |= (
            settled_extra(
                held.replaced,
                state="replaced",
                text=ended_text(
                    held.replaced, "⌛ **Expired** · a newer request replaced it"
                ),
                brief="⌛ A newer request replaced this one.",
                expires_at=None,
            )
            or {}
        )

    admin = _admin(protocol, tenant_id)
    command = confirm_with(request.agent_name)
    try:
        posted = (
            await admin.send_admin(
                asked.transport_room_id,
                body,
                message_type=AdminMessageType.AGENT_LIFECYCLE,
                thread_root_id=asked.thread_root_id,
                extra_content=extra,
            )
            if admin is not None
            else None
        )
    except Exception as exc:
        # The owner was never shown it, so it must not stay confirmable.
        await waiting.take_change_async(
            room_id, request.agent_name, nonce=request.nonce
        )
        raise RuntimeError(
            "Nothing was changed: the request for your owner to confirm could "
            f"not be posted in the room: {exc}"
        ) from exc
    if posted is None:
        await waiting.take_change_async(
            room_id, request.agent_name, nonce=request.nonce
        )
        raise RuntimeError(
            "Nothing was changed: the request for your owner to confirm could "
            "not be posted in the room."
        )
    await waiting.note_notice_async(room_id, request.agent_name, request.nonce, posted)

    async with protocol.session_factory() as session:
        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=None,
            action=AuditAction.AGENT_CHANGE_REQUESTED,
            target_type="agent",
            target_id=request.agent_id,
            details={
                "agent_name": request.agent_name,
                "requested_by_agent_id": request.requested_by_id,
                "requested_by_agent_name": request.requested_by,
                "room_id": room_id,
                "fields": list(request.fields),
                "needs_confirmation_for": list(confirming),
                "summary": list(request.summary),
            },
        )
        await session.commit()
    logger.info(
        "Agent %s asked for a change to %s that waits for its owner, in room %s",
        request.requested_by_id,
        request.agent_name,
        room_id,
    )
    owner = request.owner_name
    return {
        "status": "awaiting_confirmation",
        "agent_name": request.agent_name,
        "owner": owner,
        "fields": list(request.fields),
        "needs_confirmation_for": list(confirming),
        "confirm_with": command,
        "expires_in_seconds": int(CHANGE_CONFIRM_SECONDS),
        "message": (
            "Nothing in this request has been applied yet. It waits for "
            f"{owner}, the owner, to press Approve on Switch's notice in this "
            f"room, or send `{command}` there, within {_CHANGE_MINUTES} minutes. "
            f"If it expires, {owner} can reopen it for another {_CHANGE_MINUTES} "
            "minutes with the notice's Ask again button or "
            f"`!{CONFIRM_COMMAND} {request.agent_name} again`. Tell them what it "
            "changes and how to approve it."
        ),
    }


async def reopen_refusal(protocol: AgentCore, request: ChangeRequest) -> str | None:
    """Why the lapsed `request` no longer makes sense to reopen, or None: the
    owner, the agent that asked or the agent it changes is suspended or gone,
    an agent it would create has a taken name, an agent it changes or gives
    a service to is no longer the owner's, or one it changes no longer has
    the values it was asked about (`before`, or the room settings it had)."""
    action = request.action or {}
    kind = action.get("kind")
    async with protocol.session_factory() as session:
        suspended = await suspension_refusal(session, request)
        if suspended is not None:
            return suspended
        if await protocol.agent_store.get(session, request.requested_by_id) is None:
            return (
                f"{_code(request.requested_by)}, which asked for it, no longer exists"
            )
        if kind == "new_agent":
            if await protocol.agent_store.get_by_name_insensitive(
                session, request.agent_name
            ):
                return f"an agent named {_code(request.agent_name)} exists now"
            return None
        target = (
            await protocol.agent_store.get(session, request.agent_id)
            if request.agent_id is not None
            else None
        )
    if kind == PLUGIN_VERSION_LIVE:
        if target is None or target.owner_id != request.owner_id:
            return (
                f"{_code(request.requested_by)}, which asked for it, is no "
                f"longer {request.owner_name}'s agent"
            )
        if protocol.plugin_packages is None:
            return "plug-ins are not set up on this server"
        async with protocol.session_factory() as session:
            return await _plugin_live_refusal(session, protocol.plugin_packages, action)
    if target is None or target.owner_id != request.owner_id:
        return f"{_code(request.agent_name)} is no longer {request.owner_name}'s agent"
    if kind == "room_settings":
        port = (
            protocol.management_port() if protocol.management_port is not None else None
        )
        if port is None:
            return "agent management is turned off"
        now_in_room = await port.room_settings(
            require_tenant_id(), target.id, str(action["room_id"])
        )
        if now_in_room != action.get("was"):
            return (
                f"{_code(request.agent_name)}'s settings in this room have changed "
                "since it was asked for, so it would not do what you were shown"
            )
        return None
    if kind == "skill_attach":
        skill_id = str(action["skill_id"])
        expected_digest = str(action["attach_digest"])
        skill_tenant_id = str(action.get("tenant_id") or require_tenant_id())
        skill_store = SkillStore()
        async with tenant_session(protocol.session_factory, skill_tenant_id) as session:
            sharing_on = await skill_store.sharing_on(session)
            skill = await skill_store.get(session, skill_id)
            if skill is None or not can_read_skill(
                skill, request.owner_id, sharing_on=sharing_on
            ):
                return "this skill is no longer available to attach"
            existing = await skill_store.list_agent_skills(
                session, target.id, sharing_on=True
            )
            if any(s.id == skill.id for s in existing):
                return f"{_code(request.agent_name)} already has this skill attached"
            bundle = await skill_store.load_bundle(session, skill)
            current_digest = skill_attach_digest(
                slug=skill.slug,
                title=skill.title,
                description=skill.description,
                content=bundle.content,
                files=bundle.files,
            )
            if current_digest != expected_digest:
                return (
                    "this shared skill has changed since it was asked for, "
                    "so it would not attach what you were shown"
                )
        return None
    if kind != "agent_change":
        return None
    changes = (
        _deserialize_managed_changes(action["changes"])
        if action.get("changes") is not None
        else None
    )
    managed = None
    if changes is not None:
        port = (
            protocol.management_port() if protocol.management_port is not None else None
        )
        if port is None:
            return "agent management is turned off"
        managed = await port.managed_agent(
            require_tenant_id(), request.owner_id, target.id
        )
        if managed is None:
            return f"{_code(request.agent_name)} is no longer a managed agent"
    now = capture_before(
        changes,
        await with_instructions_now(protocol, target.id, changes, managed),
        action.get("addressing"),
        target.addressing_policy,
    )
    if now != request.before:
        return (
            f"{_code(request.agent_name)} has changed since it was asked for, "
            "so it would not do what you were shown"
        )
    return None


async def announce_lapses(protocol: AgentCore) -> None:
    """One pass of the lapse sweep: every change nobody answered in time is
    claimed and announced as expired in its room, in its notice's thread
    (under the notice, for one posted at the root), and the announcement
    edits the notice to say so and offer Ask again.

    A tenant whose admin actor this process lacks keeps its requests for one
    that has it. A request whose room is frozen or archived stays claimed
    and unannounced: the room takes no post. One that could not be posted is
    handed back, for the next pass."""
    requests = _requests(protocol)
    async with protocol.session_factory() as session:
        now = (await session.execute(select(func.now()))).scalar_one()
    for tenant_id in await tenants_with_agent_changes_lapsed(
        protocol.session_factory, now
    ):
        admin = _admin(protocol, tenant_id)
        if admin is None:
            continue
        with tenant_scope(tenant_id):
            for room_id, request in await requests.claim_lapsed_async():
                await _announce_lapse(protocol, requests, admin, room_id, request)


async def _announce_lapse(
    protocol: AgentCore,
    requests: AgentRequests,
    admin: SystemActor,
    room_id: str,
    request: ChangeRequest,
) -> None:
    async with protocol.session_factory() as session:
        room = await protocol.room_store.get(session, room_id)
    if room is None:
        raise RuntimeError(f"A lapsed change to {request.agent_name} has no room")
    state = read_only_state(room)
    if state is not None:
        logger.warning(
            "The change %s asked for to %s expired in room %s, which is %s, so "
            "it is not announced there",
            request.requested_by,
            request.agent_name,
            room_id,
            state,
        )
        return
    try:
        posted = await admin.send_admin(
            room.transport_room_id,
            f"⌛ The change {request.requested_by} asked for to "
            f"`{request.agent_name}` expired. Nothing changed. "
            f"{request.owner_name} can reopen it for {_CHANGE_MINUTES} minutes "
            f"with `!{CONFIRM_COMMAND} {request.agent_name} again`.",
            message_type=AdminMessageType.AGENT_LIFECYCLE,
            thread_root_id=request.thread_root_id or request.notice_event_id,
            extra_content=settled_extra(
                request,
                state="expired",
                text=expired_text(request),
                brief="⌛ Expired. Nothing changed.",
                expires_at=None,
            ),
        )
        failure = None if posted is not None else "the room refused the post"
    except Exception as exc:
        failure = str(exc)
    if failure is not None:
        await requests.unclaim_lapsed_async(room_id, request.agent_name, request.nonce)
        logger.warning(
            "Could not announce that the change %s asked for to %s expired in "
            "room %s (%s); trying again on the next pass",
            request.requested_by,
            request.agent_name,
            room_id,
            failure,
        )


async def lapse_loop(protocol: AgentCore) -> None:
    """`announce_lapses` every `LAPSE_EVERY_SECONDS`, for as long as it is
    owned here."""
    with no_tenant():
        while True:
            await asyncio.sleep(LAPSE_EVERY_SECONDS)
            try:
                await announce_lapses(protocol)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("Announcing expired agent changes failed", exc_info=True)


def own_agent_change_lapses(ownership: Ownership, protocol: AgentCore) -> OwnedKind:
    """Register the lapse sweep as owned work, wanted by this process; it runs
    here only while it holds it. Each request is claimed in the database
    before it is announced, so two processes overlapping as ownership moves
    announce it once."""
    running: dict[str, asyncio.Task[None]] = {}

    def launch(key: str) -> None:
        task = asyncio.create_task(lapse_loop(protocol), name="agent-change-lapses")
        running[key] = task
        task.add_done_callback(lambda done: ended(key, done))

    def ended(key: str, task: asyncio.Task[None]) -> None:
        if task.cancelled() or running.get(key) is not task:
            return
        logger.error(
            "Announcing expired agent changes stopped unexpectedly; restarting",
            exc_info=task.exception(),
        )
        launch(key)

    async def start(key: str, fence: Fence) -> None:
        launch(key)

    async def stop(key: str) -> None:
        task = running.pop(key, None)
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    kind = ownership.kind(LAPSE_KIND, start=start, stop=stop)
    kind.want(LAPSE_KEY)
    return kind


async def record_change_by_agent(
    protocol: AgentCore,
    *,
    caller_id: str,
    agent_id: str,
    fields: Sequence[str],
) -> None:
    """Write to the audit log that the agent `caller_id` changed `fields` of
    the agent `agent_id` itself, with nobody confirming."""
    async with protocol.session_factory() as session:
        caller = await protocol.agent_store.get(session, caller_id)
        target = await protocol.agent_store.get(session, agent_id)
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=None,
            action=AuditAction.AGENT_CHANGED_BY_AGENT,
            target_type="agent",
            target_id=agent_id,
            details={
                "agent_name": target.name if target is not None else None,
                "changed_by_agent_id": caller_id,
                "changed_by_agent_name": caller.name if caller is not None else None,
                "fields": list(fields),
            },
        )
        await session.commit()


async def record_new_agent_by_agent(
    protocol: AgentCore, *, caller_id: str, created: Mapping[str, Any]
) -> None:
    """Write to the audit log that the agent `caller_id` created an agent,
    as `create_agent` describes it, with nobody confirming."""
    async with protocol.session_factory() as session:
        caller = await protocol.agent_store.get(session, caller_id)
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=None,
            action=AuditAction.AGENT_CREATED_BY_AGENT,
            target_type="agent",
            target_id=created["agent_id"],
            details={
                "agent_name": created["name"],
                "created_by_agent_id": caller_id,
                "created_by_agent_name": caller.name if caller is not None else None,
                "machine_id": created["machine"]["id"],
            },
        )
        await session.commit()


async def record_confirmed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    owner_id: str,
    request: ChangeRequest,
) -> None:
    """Write to the audit log that the owner confirmed `request`, and it was
    made."""
    async with session_factory() as session:
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=owner_id,
            action=AuditAction.AGENT_CHANGE_CONFIRMED,
            target_type="agent",
            target_id=request.agent_id,
            details={
                "agent_name": request.agent_name,
                "requested_by_agent_id": request.requested_by_id,
                "requested_by_agent_name": request.requested_by,
                "fields": list(request.fields),
                "summary": list(request.summary),
                "via": "chat command",
            },
        )
        await session.commit()
