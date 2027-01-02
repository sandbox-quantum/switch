"""A app's actions: each a version 2 template, checked when the app
is installed and run with the caller's inputs.

An action's template is checked by compiling it with a value of each type
standing in for each param (`_SAMPLES`), reading the rooms it makes, and
holding them to what a app's action may make
(`rooms_yaml.check_room_setup`). Every room any of its branches makes is also
read as written: in Switch Console, of one of the app's kinds or none,
with items of its own store.
"""

from __future__ import annotations

from typing import Any

import yaml
from pydantic import ValidationError

from switch_core.apps.bundle import (
    TITLE_MAX_CHARS,
    ActionManifest,
    AppManifest,
    CheckedApp,
    check_basics,
    invalid,
    require_text,
)
from switch_core.apps.manifest import require_slug
from switch_core.rooms_yaml import (
    CONSOLE_ROOM,
    AppRun,
    ParamSpec,
    RoomSpec,
    check_room_setup,
    interpolate,
)
from switch_core.template_v2 import TemplateError, compile_v2, is_v2
from switch_core.template_yaml import load_template_yaml


def template_text(template: dict[str, Any]) -> str:
    """An action's template as the YAML document the template engine runs."""
    text: str = yaml.safe_dump(template, sort_keys=False, allow_unicode=True)
    return text


# A value of each type of param, standing in for the caller's while an
# action's template is compiled to check it.
_SAMPLES: dict[str, Any] = {
    "string": "sample",
    "number": 0,
    "boolean": False,
    "agent": "sample-agent",
    "bridge": CONSOLE_ROOM,
    "room": "sample-room",
    "user": "sample-user",
    "person": "sample-person",
    "provider": "claude",
    "location": "local",
    "machine": "sample-machine",
    "directory": "/sample",
}
_BUILTINS = {
    "$creator": "sample-creator",
    "$creator_email": "creator@example.invalid",
    "$date": "2000-01-01",
    "$timestamp": "0",
    "$agents_dir": "/sample",
}


def _sample_values(params: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for name, raw in params.items():
        spec = ParamSpec.model_validate({k: v for k, v in raw.items() if k != "if"})
        if spec.type == "enum":
            sample: Any = (spec.enum or ["sample"])[0]
        else:
            sample = _SAMPLES[spec.type]
        values[name] = [sample] if spec.multiple else sample
    return values


def _check_rooms_statically(
    action: str, template: dict[str, Any], room_kinds: list[str], apps: list[str]
) -> None:
    """Every room the template could make, whatever its conditions: in Switch
    Console, of one of the app's kinds or none, with items of its own
    store, each written out rather than taken from a param."""
    resources = template.get("resources")
    if not isinstance(resources, dict):
        return
    for key, spec in resources.items():
        if not isinstance(spec, dict) or spec.get("type") != "room":
            continue
        where = f"Action {action!r}, room {key!r}"
        if spec.get("bridge") != CONSOLE_ROOM:
            raise invalid(
                f"{where}: a app's rooms are in Switch Console, with whoever runs "
                f"the action in them; write bridge: {CONSOLE_ROOM}"
            )
        kind = spec.get("kind")
        if kind is not None and kind not in room_kinds:
            raise invalid(
                f"{where}: kind {kind!r} is not one of the app's room kinds "
                f"({', '.join(room_kinds) or 'none'}); write one of them out"
            )
        items = spec.get("items") or []
        if not isinstance(items, list):
            raise invalid(f"{where}: items is a list of {{app, type, title}}.")
        for item in items:
            app = item.get("app") if isinstance(item, dict) else None
            if app not in apps:
                raise invalid(
                    f"{where}: an item's app {app!r} is not this app's "
                    f"store ({', '.join(apps) or 'it keeps no items'})"
                )


def check_action(
    slug: str, action: ActionManifest, room_kinds: list[str], apps: list[str]
) -> dict[str, Any]:
    """The action as it is stored, once its template compiles with a value
    of each param and every room it makes may be the app's."""
    name = require_slug(action.name, "An action's name")
    title = require_text(action.title, f"Action {name!r}'s title", TITLE_MAX_CHARS)
    template = action.template
    if template.get("version") != 2 or not is_v2(template):
        raise invalid(
            f"Action {name!r}: its template is a version 2 template "
            "(version: 2, with resources)."
        )
    _check_rooms_statically(name, template, room_kinds, apps)
    params = template.get("params") or {}
    if not isinstance(params, dict) or not all(
        isinstance(spec, dict) for spec in params.values()
    ):
        raise invalid(f"Action {name!r}: params maps each param's name to its spec.")
    try:
        samples = _sample_values(params)
        text = template_text(template)
        compiled = compile_v2(text, {}, {**_BUILTINS, **samples})
        data = load_template_yaml(compiled.document)
        rooms = [data["room"]] if "room" in data else list(data.get("rooms") or [])
        values = {**_BUILTINS, **samples}
        specs = [RoomSpec.model_validate(interpolate(room, values)) for room in rooms]
        check_room_setup(
            specs,
            kickoff=None,
            app_run=AppRun(
                slug=slug,
                action=name,
                room_kinds=frozenset(room_kinds),
                apps=frozenset(apps),
            ),
        )
    except (TemplateError, yaml.YAMLError, ValidationError, ValueError) as error:
        raise invalid(f"Action {name!r}: its template does not run: {error}") from error
    return {
        "name": name,
        "title": title,
        "agentsMayRun": action.agents_may_run,
        "template": template,
    }


def check_manifest(manifest: AppManifest) -> CheckedApp:
    """Everything about a app that needs no workspace, checked."""
    basics = check_basics(manifest)
    # A app's rooms hold items of its own store, if it has one.
    stores = [basics.slug] if basics.base_url is not None else []
    actions = manifest.rooms.actions if manifest.rooms is not None else []
    return CheckedApp(
        slug=basics.slug,
        name=basics.name,
        description=basics.description,
        base_url=basics.base_url,
        item_types=basics.item_types,
        relay_url=basics.relay_url,
        open_paths=basics.open_paths,
        self_checked_paths=basics.self_checked_paths,
        urls=basics.urls,
        room_kinds=basics.room_kinds,
        actions=[
            check_action(basics.slug, action, basics.room_kinds, stores)
            for action in actions
        ],
        agents=basics.agents,
        settings=basics.settings,
        setup=basics.setup,
        about=basics.about,
        kept=basics.kept,
        hosted=basics.hosted,
    )


def action_params(template: dict[str, Any]) -> list[dict[str, Any]]:
    """The inputs an action takes, as its template declares them."""
    params = template.get("params") or {}
    out: list[dict[str, Any]] = []
    for name, raw in params.items():
        spec = ParamSpec.model_validate({k: v for k, v in raw.items() if k != "if"})
        out.append(
            {
                "name": name,
                "type": spec.type,
                "multiple": spec.multiple,
                "required": spec.is_required,
                "default": spec.default,
                "description": spec.description,
            }
        )
    return out
