"""Compile a canonical `WorkflowSpec` into Switch Template v2 YAML.

Single-room workflows compile to a `room` document (with `type: agent` +
`type: room` resources). Multi-room workflows compile to a `group` document
(`type: group` with `links`, `type: agent`, and `type: room` resources) so the
output feeds directly into `switch_core.template_v2.compile_v2()` and the
workspace template registry without any special cases.
"""

from __future__ import annotations

import re
from typing import Any, cast

import yaml

from switch_core.workflows.models import WorkflowRoomSpec, WorkflowSpec

_NON_IDENT_RE = re.compile(r"[^A-Za-z0-9_]+")


class _WorkflowYamlDumper(yaml.SafeDumper):
    """Keep multiline strings readable as literal blocks (`|`)."""


def _str_representer(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_WorkflowYamlDumper.add_representer(str, _str_representer)


def _agent_resource_key(room_key: str, agent_name: str, used_keys: set[str]) -> str:
    """Derive a valid, unique Template v2 resource key for an agent."""
    slug = _NON_IDENT_RE.sub("_", agent_name.strip().lower()).strip("_")
    if not slug or slug[0].isdigit():
        slug = f"{room_key}_{slug or 'agent'}"
    candidate = slug
    if candidate in used_keys:
        candidate = f"{room_key}_{slug}"
    suffix = 2
    while candidate in used_keys:
        candidate = f"{room_key}_{slug}_{suffix}"
        suffix += 1
    used_keys.add(candidate)
    return candidate


def _agent_connections(room: WorkflowRoomSpec) -> list[dict[str, str]]:
    """Map active (non-off) room connectors to Template v2 agent connection entries."""
    out: list[dict[str, str]] = []
    for conn in room.connectors:
        if conn.tier == "off":
            continue
        access = "write" if conn.tier in ("write", "destructive") else "read"
        out.append({"service": conn.service, "access": access})
    return out


def compile_workflow_to_template_v2(spec: WorkflowSpec) -> str:
    """Compile `spec` into canonical Switch Template v2 YAML."""
    has_agents = any(room.agents for room in spec.rooms)
    is_multi_room = len(spec.rooms) > 1

    params: dict[str, dict[str, Any]] = {}
    if has_agents and "machine" not in spec.params:
        params["machine"] = {"type": "machine"}
    for name, pspec in spec.params.items():
        entry: dict[str, Any] = {"type": pspec.type}
        if pspec.label:
            entry["label"] = pspec.label
        if pspec.description:
            entry["description"] = pspec.description
        if pspec.default is not None:
            entry["default"] = pspec.default
        if pspec.enum:
            entry["enum"] = list(pspec.enum)
        if pspec.required is not None:
            entry["required"] = pspec.required
        params[name] = entry

    resources: dict[str, dict[str, Any]] = {}
    used_keys: set[str] = {room.key for room in spec.rooms}
    group_key = "workflow_group"
    if is_multi_room:
        while group_key in used_keys:
            group_key = f"{group_key}_1"
        used_keys.add(group_key)
        group_resource: dict[str, Any] = {
            "type": "group",
            "name": spec.title,
        }
        if spec.description:
            group_resource["description"] = spec.description
        if spec.handoffs:
            group_resource["links"] = [
                {
                    "from": handoff.from_room,
                    "to": handoff.to_room,
                    "label": handoff.label,
                }
                for handoff in spec.handoffs
            ]
        resources[group_key] = group_resource

    for room in spec.rooms:
        room_agent_keys: list[str] = []
        connections = _agent_connections(room)
        skills = [skill.id for skill in room.skills]

        for agent in room.agents:
            akey = _agent_resource_key(room.key, agent.name, used_keys)
            room_agent_keys.append(akey)
            agent_res: dict[str, Any] = {
                "type": "agent",
                "display_name": agent.name,
                "provider": agent.provider,
                "machine": "{machine}",
                "directory": agent.directory or f"{{$agents_dir}}/{{{akey}.name}}",
                "auto_approve": agent.auto_approve,
                "addressing": (
                    {"anyone_in": [room.key]}
                    if agent.addressing == "room"
                    else agent.addressing
                ),
            }
            if skills:
                agent_res["skills"] = list(skills)
            if connections:
                agent_res["connections"] = [dict(c) for c in connections]
            resources[akey] = agent_res

        room_res: dict[str, Any] = {
            "type": "room",
            "name": room.name,
            "description": room.role or room.name,
        }
        if is_multi_room:
            room_res["group"] = group_key
        if room.require_private:
            room_res["require_private"] = True
            room_res["channel_type"] = "channel_private"
        if room_agent_keys:
            room_res["agents"] = room_agent_keys
        if room.docs:
            room_res["docs"] = [
                {
                    "name": doc.name,
                    "description": doc.description or doc.name,
                    "instructions": doc.instructions or f"Maintain {doc.name}.",
                    "content": doc.template,
                }
                for doc in room.docs
            ]
        if room.roles:
            room_res["roles"] = [
                {
                    "name": role.name,
                    "instructions": role.instructions or f"Act as {role.name}.",
                    "exclusive": role.exclusive,
                }
                for role in room.roles
            ]
        if room.kickoff:
            room_res["kickoff"] = room.kickoff
        resources[room.key] = room_res

    document: dict[str, Any] = {"version": 2}
    if params:
        document["params"] = params
    document["resources"] = resources

    return cast(
        str,
        yaml.dump(
            document,
            Dumper=_WorkflowYamlDumper,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        ),
    )
