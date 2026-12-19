"""What an app says about itself when it is installed, and the rules it is
held to that need neither the workspace nor the template engine.

An app is installed from a manifest, as JSON:

    {"slug": "playground", "name": "Design playground",
     "urls": ["https://switch.example.com/playground/"],
     "roomKinds": ["design"], "plugins": ["design-store"],
     "settings": {"designerAgent": "designer"},
     "actions": [{"name": "new-design", "title": "New design",
                  "agentsMayRun": true, "template": {...}}]}

Each `template` is a version 2 template (`template_v2.py`) as a JSON
object. This module checks the slug, name, URLs, kinds, plugin slugs and
settings (`check_basics`); `templates.py` checks each action's template, and
`service.Apps` what needs the workspace (the plugins exist, no other app
owns a kind). The configuration (`SWITCH_APPS`) is read with this module
alone, which the template engine imports.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from switch_core.chats import require_room_kind
from switch_core.gateway.client_apps import MAX_CLIENT_APPS, check_app_url
from switch_core.plugins.manifest import SLUG_PATTERN

NAME_MAX_CHARS = 80
TITLE_MAX_CHARS = 80
ACTIONS_MAX = 20
ROOM_KINDS_MAX = 20
PLUGINS_MAX = 20
SETTINGS_MAX_BYTES = 16 * 1024


class AppError(ValueError):
    """A refusal, reported to a person as `{"detail": {"code", "message"}}`
    and to an agent as its message."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def invalid(message: str) -> AppError:
    return AppError(422, "INVALID_APP", message)


class ActionManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str
    title: str
    agents_may_run: bool = Field(alias="agentsMayRun")
    template: dict[str, Any]


class AppManifest(BaseModel):
    """An app as it is installed: by an admin through the gateway, or by the
    server's configuration (`SWITCH_APPS`)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    slug: str
    name: str
    urls: list[str]
    room_kinds: list[str] = Field(alias="roomKinds")
    plugins: list[str]
    settings: dict[str, Any]
    actions: list[ActionManifest]


@dataclass(frozen=True)
class CheckedApp:
    """A manifest that passed every rule that needs no workspace, as it is
    stored."""

    slug: str
    name: str
    urls: list[str]
    room_kinds: list[str]
    plugins: list[str]
    settings: dict[str, Any]
    actions: list[dict[str, Any]]

    def values(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "urls": self.urls,
            "room_kinds": self.room_kinds,
            "plugins": self.plugins,
            "settings": self.settings,
            "actions": self.actions,
        }


def manifest_of(raw: Any) -> AppManifest:
    """`raw` read as a manifest; INVALID_APP saying what is wrong otherwise."""
    try:
        return AppManifest.model_validate(raw)
    except ValidationError as error:
        raise invalid(f"The app's manifest is not valid: {error}") from error


def require_slug(value: str, what: str) -> str:
    if not SLUG_PATTERN.fullmatch(value):
        raise invalid(
            f"{what} {value!r} is not a slug: a lowercase letter, then up to 39 "
            "lowercase letters, digits or hyphens."
        )
    return value


def require_unique(values: list[str], what: str) -> list[str]:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise invalid(f"The app lists {what} {value!r} twice.")
        seen.add(value)
    return values


def require_text(value: str, what: str, limit: int) -> str:
    text = value.strip()
    if not text or len(text) > limit:
        raise invalid(f"{what} is 1 to {limit} characters.")
    return text


@dataclass(frozen=True)
class Basics:
    """Everything about an app but its actions, checked."""

    slug: str
    name: str
    urls: list[str]
    room_kinds: list[str]
    plugins: list[str]
    settings: dict[str, Any]


def check_basics(manifest: AppManifest) -> Basics:
    slug = require_slug(manifest.slug, "The app's slug")
    name = require_text(manifest.name, "The app's name", NAME_MAX_CHARS)
    if len(manifest.urls) > MAX_CLIENT_APPS:
        raise invalid(f"An app is served at most at {MAX_CLIENT_APPS} URLs.")
    try:
        urls = [check_app_url(url) for url in manifest.urls]
    except ValueError as error:
        raise invalid(str(error)) from error
    require_unique(urls, "the URL")
    if len(manifest.room_kinds) > ROOM_KINDS_MAX:
        raise invalid(f"An app owns at most {ROOM_KINDS_MAX} room kinds.")
    for kind in manifest.room_kinds:
        try:
            require_room_kind(kind)
        except ValueError as error:
            raise invalid(f"Room kind {kind!r}: {error}") from error
    room_kinds = require_unique(list(manifest.room_kinds), "the room kind")
    if len(manifest.plugins) > PLUGINS_MAX:
        raise invalid(f"An app names at most {PLUGINS_MAX} plugins.")
    plugins = require_unique(
        [require_slug(p, "Plugin") for p in manifest.plugins], "the plugin"
    )
    if len(json.dumps(manifest.settings)) > SETTINGS_MAX_BYTES:
        raise invalid(f"An app's settings are at most {SETTINGS_MAX_BYTES} bytes.")
    if len(manifest.actions) > ACTIONS_MAX:
        raise invalid(f"An app has at most {ACTIONS_MAX} actions.")
    require_unique([a.name for a in manifest.actions], "the action")
    return Basics(
        slug=slug,
        name=name,
        urls=urls,
        room_kinds=room_kinds,
        plugins=plugins,
        settings=manifest.settings,
    )
