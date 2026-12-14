"""Compile a canonical `WorkflowSpec` into Switch Template v2 YAML, plus
deterministic secret-free `.workflow.yaml` import/export.

Single-room workflows compile to a `room` document (with `type: agent` +
`type: room` resources). Multi-room workflows compile to a `group` document
(`type: group` with `links`, `type: agent`, and `type: room` resources) so the
output feeds directly into `switch_core.template_v2.compile_v2()` and the
workspace template registry without any special cases.
"""

from __future__ import annotations

import json
import re
from typing import Any, cast

import yaml

from switch_core.workflows.models import (
    WorkflowAgentSpec,
    WorkflowRoomSpec,
    WorkflowSpec,
)

_NON_IDENT_RE = re.compile(r"[^A-Za-z0-9_]+")
WORKFLOW_BUNDLE_SCHEMA = "switch.workflow/v1"
WORKFLOW_SPEC_COMMENT_PREFIX = "# switch-workflow-spec-v1: "


class _WorkflowYamlDumper(yaml.SafeDumper):
    """Keep multiline strings readable as literal blocks (`|`)."""


class _NoAliasSafeLoader(yaml.SafeLoader):
    """SafeLoader that rejects YAML aliases/anchors to prevent alias-bomb DoS."""

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node:
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError(
                "YAML aliases and anchors are not allowed in workflow imports."
            )
        return super().compose_node(parent, index)


def _safe_load_no_alias(text: str) -> Any:
    return yaml.load(text, Loader=_NoAliasSafeLoader)


def _strip_workflow_spec_trailer(yaml_text: str) -> str:
    return "\n".join(
        line
        for line in yaml_text.splitlines()
        if not line.startswith(WORKFLOW_SPEC_COMMENT_PREFIX)
    )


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


def _template_room_instructions(room: WorkflowRoomSpec, spec: WorkflowSpec) -> str:
    """Build deterministic room instructions embedded into Template v2 YAML."""
    lines: list[str] = [f"Workflow: {spec.title}", f"Room: {room.name}"]
    if room.role:
        lines.extend(["", "### Behavior", room.role])
    if room.triggers:
        lines.extend(["", "### Triggers"])
        for t in room.triggers:
            if t.kind == "url_pattern" and t.pattern:
                lines.append(f"- Watch for `{t.pattern}` URLs.")
            elif t.kind == "reaction" and t.emojis:
                lines.append(f"- Act when reactions {', '.join(t.emojis)} are added.")
            elif t.kind == "schedule" and t.cron:
                lines.append(f"- Scheduled run: `{t.cron}` ({t.timezone}).")
    if room.skills:
        lines.extend(["", "### Skills"])
        for skill in room.skills:
            if skill.overrides:
                ov = ", ".join(f"{k}={v}" for k, v in sorted(skill.overrides.items()))
                lines.append(f"- `{skill.id}` ({ov})")
            else:
                lines.append(f"- `{skill.id}`")
    active_conns = [c for c in room.connectors if c.tier != "off"]
    if active_conns:
        lines.extend(["", "### Connectors"])
        for c in active_conns:
            scope_str = f" (scope: {c.scope})" if c.scope else ""
            lines.append(f"- `{c.service}`: {c.tier}{scope_str}")
    outbound = [h for h in spec.handoffs if h.from_room == room.key]
    if outbound:
        lines.extend(["", "### Handoffs"])
        for h in outbound:
            criteria = h.agent_criteria or h.label
            lines.append(f"- Escalate to `{h.to_room}` when: {criteria}")
    return "\n".join(lines).strip()


def _template_agent_instructions(
    agent: WorkflowAgentSpec, room: WorkflowRoomSpec, spec: WorkflowSpec
) -> str:
    parts = [
        f"You are @{agent.name} for {spec.title}, operating in {room.name}.",
    ]
    if agent.instructions:
        parts.append(agent.instructions.strip())
    parts.append(_template_room_instructions(room, spec))
    return "\n\n".join(p for p in parts if p)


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
                "instructions": _template_agent_instructions(agent, room, spec),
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
            "instructions": _template_room_instructions(room, spec),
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

    rendered = cast(
        str,
        yaml.dump(
            document,
            Dumper=_WorkflowYamlDumper,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        ),
    )
    # Append the lossless, secret-free `switch.workflow/v1` spec as a YAML
    # comment trailer so `lint_template` and `compile_v2` see pure Template v2
    # while saved workspace templates reopen into Workflow Studio losslessly.
    encoded = json.dumps(
        export_workflow_spec_dict(spec),
        separators=(",", ":"),
        ensure_ascii=False,
    )
    if not rendered.endswith("\n"):
        rendered += "\n"
    return f"{rendered}{WORKFLOW_SPEC_COMMENT_PREFIX}{encoded}\n"


def export_workflow_spec_dict(spec: WorkflowSpec) -> dict[str, Any]:
    """Return a secret-free portable `switch.workflow/v1` mapping."""
    raw = spec.model_dump(mode="json", exclude={"buddy_room_id"})
    for room in raw.get("rooms", []):
        room.pop("room_id", None)
    return {"schema": WORKFLOW_BUNDLE_SCHEMA, **raw}


def export_workflow_yaml(spec: WorkflowSpec) -> str:
    """Export a secret-free portable `switch.workflow/v1` YAML bundle."""
    bundle = export_workflow_spec_dict(spec)
    return cast(
        str,
        yaml.dump(
            bundle,
            Dumper=_WorkflowYamlDumper,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        ),
    )


def extract_workflow_spec_from_template(yaml_text: str) -> WorkflowSpec | None:
    """Extract a lossless `WorkflowSpec` from a saved workflow template, or None."""
    if not yaml_text or WORKFLOW_SPEC_COMMENT_PREFIX not in yaml_text:
        return None
    for line in reversed(yaml_text.splitlines()):
        if line.startswith(WORKFLOW_SPEC_COMMENT_PREFIX):
            raw_json = line[len(WORKFLOW_SPEC_COMMENT_PREFIX) :].strip()
            try:
                parsed = json.loads(raw_json)
            except ValueError:
                return None
            if not isinstance(parsed, dict):
                return None
            try:
                return _validate_workflow_mapping(parsed)
            except Exception:
                return None
    return None


def _validate_workflow_mapping(raw_mapping: dict[str, Any]) -> WorkflowSpec:
    payload = dict(raw_mapping)
    payload.pop("schema", None)
    payload.pop("buddy_room_id", None)
    rooms_raw = payload.get("rooms")
    if isinstance(rooms_raw, list):
        cleaned_rooms = []
        for room in rooms_raw:
            if isinstance(room, dict):
                r = dict(room)
                r.pop("room_id", None)
                cleaned_rooms.append(r)
            else:
                cleaned_rooms.append(room)
        payload["rooms"] = cleaned_rooms
    return WorkflowSpec.model_validate(payload)


def parse_imported_workflow_yaml(yaml_text: str) -> WorkflowSpec:
    """Deterministically parse a portable `.workflow.yaml` into a validated `WorkflowSpec`.

    Rejects YAML aliases/anchors (preventing alias-bomb DoS), strips any
    environment-specific IDs (`room_id`, `buddy_room_id`), and verifies that
    any `# switch-workflow-spec-v1:` template trailer matches the visible YAML
    structurally (preventing hidden spec smuggling).
    """
    if not yaml_text or not yaml_text.strip():
        raise ValueError("Workflow YAML must not be empty.")
    try:
        parsed = _safe_load_no_alias(_strip_workflow_spec_trailer(yaml_text))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML syntax: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Workflow YAML must be a mapping with 'title' and 'rooms'.")

    embedded = extract_workflow_spec_from_template(yaml_text)
    if embedded is not None:
        recompiled_visible = _strip_workflow_spec_trailer(
            compile_workflow_to_template_v2(embedded)
        )
        expected_visible = _safe_load_no_alias(recompiled_visible)
        if parsed != expected_visible:
            raise ValueError(
                "Embedded workflow metadata does not match the visible YAML document."
            )
        return embedded

    nested_spec = parsed.get("workflow_spec") or parsed.get("spec")
    payload = dict(nested_spec) if isinstance(nested_spec, dict) else dict(parsed)
    return _validate_workflow_mapping(payload)
