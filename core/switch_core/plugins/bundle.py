"""What a plug-in says about itself when it is installed, and the rules it is
held to that need neither the workspace nor the template engine.

A plug-in is everything installed together, from one manifest, as JSON. Every
part after the name is optional:

    {"slug": "playground", "name": "Design playground",
     "description": "Design web pages with an agent, live beside the chat.",
     "items": {"baseUrl": "https://designs.example.com",
               "types": [{"name": "design", "instructions": "...",
                          "accesses": ["read", "write"]}]},
     "screens": {"urls": ["https://switch.example.com/playground/"]},
     "rooms": {"kinds": ["design"],
               "actions": [{"name": "new-design", "title": "New design",
                            "agentsMayRun": true, "template": {...}}]},
     "agents": [{"key": "designer", "description": "...",
                 "instructions": "..."}],
     "settings": {"designerAgent": "designer"}}

- `items`: the outside store that keeps the plug-in's items in rooms, and the
  types it keeps. A plug-in with items shares a secret with Switch.
- `screens`: where its web app is served; Switch's sign-in hands back to it
  and the Origin check lets it call the gateway.
- `rooms`: the kinds of room only its actions make, and the actions, each a
  version 2 template run with the caller's inputs (`actions.py`).
- `agents`: the agents it needs, each with the instructions it brings. An
  installer points each at an agent of the workspace in `settings`.
- `settings`: the plug-in's own configuration, which Switch stores and shows.

This module checks everything but the actions' templates, which `actions.py`
checks, and what needs the workspace, which `service.Plugins` checks.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from switch_core.chats import require_room_kind
from switch_core.gateway.client_apps import MAX_CLIENT_APPS, check_app_url
from switch_core.plugins.manifest import (
    PluginError,
    item_types_of,
    require_base_url,
    require_name,
    require_slug,
)
from switch_core.text_limits import INSTRUCTIONS_MAX_CHARS

DESCRIPTION_MAX_CHARS = 500
TITLE_MAX_CHARS = 80
ACTIONS_MAX = 20
ROOM_KINDS_MAX = 20
AGENTS_MAX = 20
SETTINGS_MAX_BYTES = 16 * 1024


def invalid(message: str) -> PluginError:
    return PluginError(422, "INVALID_PLUGIN", message)


class ItemsPart(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_url: str = Field(alias="baseUrl")
    types: list[dict[str, Any]]


class ScreensPart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    urls: list[str]


class ActionManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str
    title: str
    agents_may_run: bool = Field(alias="agentsMayRun")
    template: dict[str, Any]


class RoomsPart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kinds: list[str]
    actions: list[ActionManifest]


class AgentPart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    description: str
    instructions: str


class PluginManifest(BaseModel):
    """A plug-in as it is installed: by an admin through the gateway, or by
    the server's configuration (`SWITCH_PLUGINS`)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    slug: str
    name: str
    description: str | None = None
    items: ItemsPart | None = None
    screens: ScreensPart | None = None
    rooms: RoomsPart | None = None
    agents: list[AgentPart] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class CheckedPlugin:
    """A manifest that passed every rule that needs no workspace, as it is
    stored (bar the secret, which the store's address goes with)."""

    slug: str
    name: str
    description: str | None
    base_url: str | None
    item_types: list[dict[str, Any]]
    urls: list[str]
    room_kinds: list[str]
    actions: list[dict[str, Any]]
    agents: list[dict[str, Any]]
    settings: dict[str, Any]

    @property
    def has_store(self) -> bool:
        return self.base_url is not None

    def values(self) -> dict[str, Any]:
        """Its columns, the secret aside."""
        return {
            "name": self.name,
            "description": self.description,
            "base_url": self.base_url,
            "item_types": self.item_types,
            "urls": self.urls,
            "room_kinds": self.room_kinds,
            "actions": self.actions,
            "agents": self.agents,
            "settings": self.settings,
        }


def manifest_of(raw: Any) -> PluginManifest:
    """`raw` read as a manifest; INVALID_PLUGIN saying what is wrong otherwise."""
    try:
        return PluginManifest.model_validate(raw)
    except ValidationError as error:
        raise invalid(f"The plug-in's manifest is not valid: {error}") from error


def require_unique(values: list[str], what: str) -> list[str]:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise invalid(f"The plug-in lists {what} {value!r} twice.")
        seen.add(value)
    return values


def require_text(value: str, what: str, limit: int) -> str:
    text = value.strip()
    if not text or len(text) > limit:
        raise invalid(f"{what} is 1 to {limit} characters.")
    return text


@dataclass(frozen=True)
class Basics:
    """Everything about a plug-in but its actions, checked."""

    slug: str
    name: str
    description: str | None
    base_url: str | None
    item_types: list[dict[str, Any]]
    urls: list[str]
    room_kinds: list[str]
    agents: list[dict[str, Any]]
    settings: dict[str, Any]


def _check_urls(screens: ScreensPart | None) -> list[str]:
    if screens is None:
        return []
    if len(screens.urls) > MAX_CLIENT_APPS:
        raise invalid(
            f"A plug-in's screens are served at most at {MAX_CLIENT_APPS} URLs."
        )
    try:
        urls = [check_app_url(url) for url in screens.urls]
    except ValueError as error:
        raise invalid(str(error)) from error
    return require_unique(urls, "the URL")


def _check_kinds(rooms: RoomsPart | None) -> list[str]:
    if rooms is None:
        return []
    if len(rooms.kinds) > ROOM_KINDS_MAX:
        raise invalid(f"A plug-in owns at most {ROOM_KINDS_MAX} room kinds.")
    for kind in rooms.kinds:
        try:
            require_room_kind(kind)
        except ValueError as error:
            raise invalid(f"Room kind {kind!r}: {error}") from error
    if len(rooms.actions) > ACTIONS_MAX:
        raise invalid(f"A plug-in has at most {ACTIONS_MAX} actions.")
    require_unique([a.name for a in rooms.actions], "the action")
    return require_unique(list(rooms.kinds), "the room kind")


def _check_agents(agents: list[AgentPart]) -> list[dict[str, Any]]:
    if len(agents) > AGENTS_MAX:
        raise invalid(f"A plug-in names at most {AGENTS_MAX} agents.")
    require_unique([a.key for a in agents], "the agent")
    out: list[dict[str, Any]] = []
    for agent in agents:
        key = require_slug(agent.key, "An agent's key")
        description = require_text(
            agent.description, f"Agent {key!r}'s description", DESCRIPTION_MAX_CHARS
        )
        if len(agent.instructions) > INSTRUCTIONS_MAX_CHARS:
            raise invalid(
                f"Agent {key!r} has instructions longer than "
                f"{INSTRUCTIONS_MAX_CHARS:,} characters."
            )
        out.append(
            {"key": key, "description": description, "instructions": agent.instructions}
        )
    return out


def check_basics(manifest: PluginManifest) -> Basics:
    slug = require_slug(manifest.slug, "The plug-in's slug")
    name = require_name(manifest.name)
    description = (
        require_text(manifest.description, "Its description", DESCRIPTION_MAX_CHARS)
        if manifest.description is not None
        else None
    )
    base_url: str | None = None
    item_types: list[dict[str, Any]] = []
    if manifest.items is not None:
        base_url = require_base_url(manifest.items.base_url)
        item_types = [t.as_json() for t in item_types_of(manifest.items.types)]
    if len(json.dumps(manifest.settings)) > SETTINGS_MAX_BYTES:
        raise invalid(f"A plug-in's settings are at most {SETTINGS_MAX_BYTES} bytes.")
    return Basics(
        slug=slug,
        name=name,
        description=description,
        base_url=base_url,
        item_types=item_types,
        urls=_check_urls(manifest.screens),
        room_kinds=_check_kinds(manifest.rooms),
        agents=_check_agents(manifest.agents),
        settings=manifest.settings,
    )
