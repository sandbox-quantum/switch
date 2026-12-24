"""A workspace's devices, the agents managed on them and the operations sent
to them, as one person may see them. Managed agents are everyone's to an
admin of the workspace or of its organization and their own to anyone else.
Devices are a person's own on the workspace's Devices page, admins included;
Organization › Devices lists everyone's. Removed devices are left out.

Organization › Devices reads each of its workspaces through this too, on
that workspace's own session, so a row says nothing of which workspace it is
in.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.authz import Principal, can_oversee
from switch_core.box_cluster import box_cluster_on
from switch_core.config import ControllerRelease
from switch_core.db.models import AgentController, AgentDefinition
from switch_core.db.stores.hosted_machine_store import machines_of_controllers
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.hosted_machines import machine_rest
from switch_core.management.placement import is_revoked
from switch_core.management.schemas import (
    agent_status_from,
    connection_view,
    operation_view,
    release_view,
    release_withheld_view,
    updated_by_console,
    wire_time,
    wire_time_or_none,
)
from switch_core.management.service import OPERATION_LIST_LIMIT, ManagementService
from switch_core.process_lease import ProcessLeases
from switch_core.visibility.box_update_now import version_views

DeviceType = Literal["computer", "remote_ssh", "cloud"]


def device_type(controller: AgentController) -> DeviceType:
    """What the device is, as people tell them apart. A controller Switch
    Console starts on an SSH host says Console updates it; Console's own says
    so too, but enrolls as a `console` controller. Older controllers say
    neither, and read as computers."""
    if controller.kind == "ec2":
        return "cloud"
    status = controller.status or {}
    updated_by = (status.get("controller") or {}).get("updated_by")
    if controller.kind == "daemon" and updated_by == "console":
        return "remote_ssh"
    return "computer"


# The longest a device's own words (a sign-in or update problem, why an agent
# stopped) are passed on, so a report cannot fill a page.
_REPORTED_TEXT_MAX = 500


# The most providers a device's report is read for: more than Switch Console
# offers, so a real report is never cut short.
_REPORTED_PROVIDERS_MAX = 32


def _reported_text(value: object) -> str | None:
    return value[:_REPORTED_TEXT_MAX] if isinstance(value, str) else None


def _provider_reports(controller: AgentController) -> list[dict[str, Any]]:
    """Each provider the controller last reported: installed or not, its
    sign-in, version and when it checked.

    Named fields only: a controller's status takes keys this server doesn't
    know, and whatever else a device put in its report is not passed on to
    everyone who may see the device."""
    providers = (controller.status or {}).get("providers")
    return [
        {
            "provider": entry["provider"][:_REPORTED_TEXT_MAX],
            "installed": entry.get("installed") is True,
            "version": _reported_text(entry.get("version")),
            "auth": _reported_text(entry.get("auth")),
            "auth_source": _reported_text(entry.get("auth_source")),
            "checked_at": _reported_text(entry.get("checked_at")),
            "reason": _reported_text(entry.get("reason")),
            "auth_problem": _reported_text(entry.get("auth_problem")),
            # Signed in through the box's model login for this model provider.
            "box_model_login": _reported_text(entry.get("box_model_login")),
        }
        for entry in (providers if isinstance(providers, list) else [])[
            :_REPORTED_PROVIDERS_MAX
        ]
        if isinstance(entry, dict) and isinstance(entry.get("provider"), str)
    ]


def _update_report(controller: AgentController) -> dict[str, Any] | None:
    """Where the controller last said it stands in moving to a release, by
    the same named fields only as its providers."""
    update = (controller.status or {}).get("update")
    if not isinstance(update, dict):
        return None
    return {
        "target": _reported_text(update.get("target")),
        "state": _reported_text(update.get("state")),
        "problem": _reported_text(update.get("problem")),
    }


def _device(
    controller: AgentController,
    state: str,
    placed: list[AgentDefinition],
    owner_name: str,
    viewer: Principal,
    leases: ProcessLeases,
    release: ControllerRelease | None,
    cloud_rest: dict[str, Any] | None,
) -> dict[str, Any]:
    owns = controller.owner_id == viewer.id
    cloud = controller.kind == "ec2"
    # What it last reported running, while it is connected: an offline
    # device's last report says nothing of now.
    running = 0
    for row in placed if state == "online" else []:
        status = agent_status_from(controller, row.agent_id)
        if status is not None and status.get("process") == "running":
            running += 1
    return {
        "id": controller.id,
        "name": controller.name,
        "description": controller.description,
        "kind": controller.kind,
        "type": device_type(controller),
        "platform": controller.platform,
        "version": controller.version,
        "state": state,
        "last_seen_at": wire_time_or_none(controller.last_seen_at),
        "created_at": wire_time(controller.created_at),
        "owner_id": controller.owner_id,
        "owner_name": owner_name,
        "providers": [entry["provider"] for entry in _provider_reports(controller)],
        "agents_total": len(placed),
        "agents_running": running,
        # Its owner renames it and asks it to re-check its providers; it is
        # removed by its owner or an admin. Switch does both for a cloud
        # device (`service.refuse_cloud`).
        "can_edit": owns and not cloud,
        "can_recheck": owns,
        "can_remove": can_oversee(viewer, controller.owner_id) and not cloud,
        # Its health, for whoever sees it: when it connected or why it went,
        # whether it runs the release Switch names, and each provider's
        # install and sign-in as it last reported them.
        "connection": connection_view(controller, leases),
        "release": release_view(controller, release),
        "release_withheld": release_withheld_view(controller, release),
        "update": _update_report(controller),
        "updated_by_console": updated_by_console(controller),
        "provider_reports": _provider_reports(controller),
        # For a Switch Cloud device, what of its machine says whether it
        # rests (`machine_rest`), so anyone who sees it is told it is asleep
        # rather than offline. Null for any other device, and for a cloud
        # device on no machine that serves the workspace. A cloud device's
        # version is added after, where there is one (`cloud_version`).
        "cloud_rest": cloud_rest,
    }


def _managed_agent(
    row: AgentDefinition,
    name: str,
    display_name: str | None,
    controller: AgentController | None,
    state: str | None,
    owner_name: str,
    viewer: Principal,
) -> dict[str, Any]:
    owns = row.owner_id == viewer.id
    status = agent_status_from(controller, row.agent_id)
    return {
        "agent_id": row.agent_id,
        "name": name,
        "display_name": display_name,
        "provider": row.definition.get("provider"),
        "controller_id": row.controller_id,
        "controller_name": None if controller is None else controller.name,
        "controller_kind": None if controller is None else controller.kind,
        "controller_state": state,
        "desired_state": row.desired_state,
        # What its device last reported of it: null before it has, and for
        # one placed nowhere. `updating` while its device runs an older
        # revision of its definition than the latest.
        "process": None if status is None else status.get("process"),
        "process_reason": None
        if status is None
        else _reported_text(status.get("reason")),
        "process_detail": None
        if status is None
        else _reported_text(status.get("detail")),
        "updating": status is not None
        and status.get("applied_revision") != row.revision,
        "owner_id": row.owner_id,
        "owner_name": owner_name,
        # Its owner starts, stops, restarts and edits it; it is stopped being
        # managed, or deleted, by its owner or an admin.
        "can_edit": owns,
        "can_delete": can_oversee(viewer, row.owner_id),
    }


async def workspace_devices(
    session: AsyncSession,
    management: ManagementService,
    user_store: UserStore,
    tenant_id: str,
    viewer: Principal,
    *,
    everyones_devices: bool,
) -> dict[str, list[dict[str, Any]]]:
    """`{devices, managed_agents, operations}` in the workspace `session` is
    bound to. The managed agents are everyone's when `viewer.is_admin`, else
    the viewer's own. The devices, and the operations sent to them, are
    everyone's only when `everyones_devices` and `viewer.is_admin`, else the
    viewer's own. `viewer.is_admin` is the caller's to have checked; nothing
    here does."""
    if viewer.is_admin:
        definitions = await management.definitions.list_for_tenant(session, tenant_id)
    else:
        assert viewer.id is not None
        definitions = await management.definitions.list_for_owner(
            session, tenant_id, viewer.id
        )
    if viewer.is_admin and everyones_devices:
        controllers = await management.controllers.list_for_tenant(session, tenant_id)
    else:
        assert viewer.id is not None
        controllers = await management.controllers.list_for_owner(
            session, tenant_id, viewer.id
        )
    leases = await management.leases(session)
    states = {c.id: management.state_of(c, leases) for c in controllers}
    by_id = {c.id: c for c in controllers}
    owners = await user_store.names_by_id(
        session,
        {c.owner_id for c in controllers} | {row.owner_id for row, _ in definitions},
    )
    placed: dict[str, list[AgentDefinition]] = {}
    for row, _agent in definitions:
        if row.controller_id is not None:
            placed.setdefault(row.controller_id, []).append(row)
    release = management.settings.controller_release
    listed = [c for c in controllers if not is_revoked(c)]
    machines = await machines_of_controllers(
        session, tenant_id, [c.id for c in listed if device_type(c) == "cloud"]
    )
    now = datetime.now(UTC)
    devices = [
        _device(
            c,
            states[c.id],
            placed.get(c.id, []),
            owners[c.owner_id],
            viewer,
            leases,
            release,
            None if c.id not in machines else machine_rest(*machines[c.id], c, now),
        )
        for c in listed
    ]
    if box_cluster_on() and viewer.id is not None:
        # A Switch Cloud device's version, for whoever sees the device
        # (`box_update_now`): only its owner may update it, so to anyone
        # else it says so (`can_update` false). Absent for any other device.
        versions = await version_views(
            session,
            {
                controller_id: found
                for controller_id, found in machines.items()
                if found[0].backend == "box"
            },
            viewer.id,
            now,
        )
        for device in devices:
            if device["id"] in versions:
                device["cloud_version"] = versions[device["id"]]
    managed_agents = []
    for row, agent in definitions:
        controller = None if row.controller_id is None else by_id.get(row.controller_id)
        if row.controller_id is not None and controller is None:
            # Placed on a device the viewer's list leaves out: someone
            # else's. The row still says where the agent is.
            controller = await management.controllers.get(
                session, tenant_id, row.controller_id
            )
        managed_agents.append(
            _managed_agent(
                row,
                agent.name,
                agent.display_name,
                controller,
                None if controller is None else management.state_of(controller, leases),
                owners[row.owner_id],
                viewer,
            )
        )
    operations = await management.operations.list_for_controllers(
        session, tenant_id, list(by_id), OPERATION_LIST_LIMIT
    )
    return {
        "devices": devices,
        "managed_agents": managed_agents,
        "operations": [
            operation_view(operation, with_output=False) for operation in operations
        ],
    }
