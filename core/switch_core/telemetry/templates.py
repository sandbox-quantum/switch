"""Which template a run or a room came from, for `template_run` and
`room_created`: an official one by its slug, never a saved one's name."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from switch_core.official_templates import OFFICIAL_PREFIX, official_templates
from switch_core.telemetry.service import TelemetryService, emit_safely

# Each official template's name, as a room made from it is told it was.
_OFFICIAL_NAMES = {
    template.name: template.id.removeprefix(OFFICIAL_PREFIX)
    for switch_buddy in (True, False)
    for template in official_templates(switch_buddy)
}


def template_of_run(template_id: str | None) -> str:
    """An official template's slug, `saved` for any other stored template,
    or `custom` for a document run without one."""
    if template_id is None:
        return "custom"
    if template_id.startswith(OFFICIAL_PREFIX):
        return template_id.removeprefix(OFFICIAL_PREFIX)
    return "saved"


def template_of_room(from_template: bool, template_name: str | None) -> str:
    """The template a room was made from, as far as its name says: an
    official template's slug when the run was named as one, `saved` for any
    other template, `none` for a room made by hand. A saved template named
    exactly as an official one reads as that one."""
    if not from_template:
        return "none"
    if template_name is not None and template_name in _OFFICIAL_NAMES:
        return _OFFICIAL_NAMES[template_name]
    return "saved"


def report_template_run(
    telemetry: TelemetryService | None,
    *,
    template_id: str | None,
    run_by_kind: Literal["user", "agent"],
    result: Mapping[str, Any],
) -> None:
    """`template_run` for a run Switch made, from what it answered: a room
    (`room_id`), a group of rooms (`rooms`), and any agents it created."""
    if "rooms" in result:
        rooms = len(result.get("rooms") or [])
    else:
        rooms = 1 if result.get("room_id") else 0
    emit_safely(
        telemetry,
        "template_run",
        {
            "template": template_of_run(template_id),
            "run_by_kind": run_by_kind,
            "ran_on": "server",
            "room_count": rooms,
            "agent_count": len(result.get("created_agents") or []),
        },
    )
