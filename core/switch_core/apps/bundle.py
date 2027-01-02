"""What a app says about itself when it is installed, and the rules it is
held to that need neither the workspace nor the template engine.

A app is everything installed together, from one manifest, as JSON. Every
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
     "settings": {"designerAgent": "designer"},
     "about": {"howItWorks": ["Describe the page you want", "..."],
               "color": "pink", "cover": "cover.png"}}

- `items`: the outside store that keeps the app's items in rooms, and the
  types it keeps. A app with items shares a secret with Switch. Agents
  reach the store through Switch's relay (`relay.py`): `relayUrl` is where
  Switch reaches it when that is not `baseUrl` (an address inside the
  cluster), `openPaths` the GET paths it serves with no pass (its publish
  script), `selfCheckedPaths` the GET path prefixes it checks a token of its
  own on (its view pages). Or `{"store": "switch", "types": [...]}` with no
  address at all: Switch keeps the items itself (`kept_store.py`).
- `screens`: where its web app is served; Switch's sign-in hands back to it
  and the Origin check lets it call the gateway. Or `{"hosted": true}`:
  Switch serves it itself, from a package uploaded for the app
  (`packages.py`, `hosted.py`).
- `rooms`: the kinds of room only its actions make, and the actions, each a
  version 2 template run with the caller's inputs (`actions.py`).
- `agents`: the agents it needs, each with the instructions it brings. An
  installer points each at an agent of the workspace in `settings`.
- `settings`: the app's own configuration, which Switch stores and shows.
- `setup`: what the workspace fills in for the app to run, each entry
  naming the setting it fills by `key`, its `type` ("agent", "choice" with
  `options`, or "text"), a `label` and a `description`. A `required` one left
  empty holds the app's actions back. The setting's value in `settings`
  is what it starts as.
- `about`: how it is shown to people where apps are listed: the steps of
  `howItWorks`, the `color` of its tile, and a `cover` image, a file of the
  hosted screens' package named by its path under `ui/`.

This module checks everything but the actions' templates, which `actions.py`
checks, and what needs the workspace, which `service.Apps` checks.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from switch_core.apps.manifest import (
    AppError,
    item_types_of,
    require_base_url,
    require_name,
    require_slug,
)
from switch_core.chats import require_room_kind
from switch_core.gateway.client_apps import MAX_CLIENT_APPS, check_app_url
from switch_core.text_limits import INSTRUCTIONS_MAX_CHARS

DESCRIPTION_MAX_CHARS = 500
TITLE_MAX_CHARS = 80
ACTIONS_MAX = 20
ROOM_KINDS_MAX = 20
RELAY_PATHS_MAX = 20
RELAY_PATH_MAX_CHARS = 200
AGENTS_MAX = 20
SETTINGS_MAX_BYTES = 16 * 1024
HOW_IT_WORKS_MAX = 5
SETUP_MAX = 12
SETUP_OPTIONS_MAX = 10
SETUP_VALUE_MAX_CHARS = 500
SETUP_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}")
HOW_IT_WORKS_STEP_MAX_CHARS = 1000
COVER_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}\.(?:png|jpe?g|webp)")
# What `apps.base_url` holds for a app whose items Switch keeps: no
# address, and never shown as one.
KEPT_STORE = "switch:kept"
# Slugs the gateway's own routes under `/apps/` are named by.
RESERVED_SLUGS = frozenset({"drafts", "packages", "official"})


def invalid(message: str) -> AppError:
    return AppError(422, "INVALID_APP", message)


class ItemsPart(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_url: str | None = Field(default=None, alias="baseUrl")
    # "switch": Switch keeps the items itself, and `baseUrl` is left out.
    store: Literal["switch"] | None = None
    types: list[dict[str, Any]]
    relay_url: str | None = Field(default=None, alias="relayUrl")
    open_paths: list[str] = Field(default_factory=list, alias="openPaths")
    self_checked_paths: list[str] = Field(
        default_factory=list, alias="selfCheckedPaths"
    )


class ScreensPart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    urls: list[str] | None = None
    # Switch serves the screens itself, and `urls` is left out.
    hosted: bool = False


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


class AboutPart(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    how_it_works: list[str] = Field(default_factory=list, alias="howItWorks")
    color: Literal["pink", "green", "blue", "yellow", "lilac"] | None = None
    cover: str | None = None


class SetupPart(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    key: str
    type: Literal["agent", "choice", "text"]
    label: str
    description: str
    required: bool = False
    # The values a choice is picked from.
    options: list[str] = Field(default_factory=list)
    placeholder: str | None = None
    # For type == "agent": links to an entry in `agents[]` for guided creation,
    # and indicates whether actions auto-invite the designated agent.
    agent_key: str | None = Field(default=None, alias="agentKey")
    auto_invite: bool = Field(default=False, alias="autoInvite")


class AppManifest(BaseModel):
    """A app as it is installed through the gateway."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    slug: str
    name: str
    description: str | None = None
    items: ItemsPart | None = None
    screens: ScreensPart | None = None
    rooms: RoomsPart | None = None
    agents: list[AgentPart] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)
    setup: list[SetupPart] = Field(default_factory=list)
    about: AboutPart | None = None


@dataclass(frozen=True)
class CheckedApp:
    """A manifest that passed every rule that needs no workspace, as it is
    stored (bar the secret, which the store's address goes with)."""

    slug: str
    name: str
    description: str | None
    base_url: str | None
    item_types: list[dict[str, Any]]
    relay_url: str | None
    open_paths: list[str]
    self_checked_paths: list[str]
    urls: list[str]
    room_kinds: list[str]
    actions: list[dict[str, Any]]
    agents: list[dict[str, Any]]
    settings: dict[str, Any]
    setup: list[dict[str, Any]]
    about: dict[str, Any]
    # Switch keeps its items (`base_url` is then `KEPT_STORE`), and serves
    # its screens (`urls` is then empty until the install says where).
    kept: bool
    hosted: bool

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
            "relay_url": self.relay_url,
            "open_paths": self.open_paths,
            "self_checked_paths": self.self_checked_paths,
            "urls": self.urls,
            "room_kinds": self.room_kinds,
            "actions": self.actions,
            "agents": self.agents,
            "settings": self.settings,
            "setup": self.setup,
            "about": self.about,
            "kept": self.kept,
            "hosted": self.hosted,
        }


def manifest_of(raw: Any) -> AppManifest:
    """`raw` read as a manifest; INVALID_APP saying what is wrong otherwise."""
    try:
        return AppManifest.model_validate(raw)
    except ValidationError as error:
        raise invalid(f"The app's manifest is not valid: {error}") from error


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
    """Everything about a app but its actions, checked."""

    slug: str
    name: str
    description: str | None
    base_url: str | None
    item_types: list[dict[str, Any]]
    relay_url: str | None
    open_paths: list[str]
    self_checked_paths: list[str]
    urls: list[str]
    room_kinds: list[str]
    agents: list[dict[str, Any]]
    settings: dict[str, Any]
    setup: list[dict[str, Any]]
    about: dict[str, Any]
    kept: bool
    hosted: bool


def setup_value_problem(slot: dict[str, Any], value: Any) -> str | None:
    """Why `value` cannot fill `slot`, or None where it can. An empty text
    empties it."""
    label = slot["label"]
    if not isinstance(value, str) or len(value) > SETUP_VALUE_MAX_CHARS:
        return f"{label} is a text of at most {SETUP_VALUE_MAX_CHARS} characters."
    if slot["type"] == "choice" and value and value not in slot["options"]:
        return f"{label} is one of {', '.join(slot['options'])}."
    return None


def setup_missing(setup: list[dict[str, Any]], settings: dict[str, Any]) -> list[str]:
    """The labels of the required entries of `setup` that `settings` leaves
    empty."""
    return [
        slot["label"]
        for slot in setup
        if slot["required"] and not settings.get(slot["key"])
    ]


def _check_setup(
    setup: list[SetupPart], settings: dict[str, Any]
) -> list[dict[str, Any]]:
    if len(setup) > SETUP_MAX:
        raise invalid(f"A app's `setup` has at most {SETUP_MAX} entries.")
    require_unique([slot.key for slot in setup], "the setup key")
    out: list[dict[str, Any]] = []
    for slot in setup:
        if not SETUP_KEY.fullmatch(slot.key):
            raise invalid(
                f"Setup key {slot.key!r} is not a setting's name: a letter, then "
                "up to 39 letters, digits or underscores."
            )
        options = [
            require_text(option, f"An option of {slot.key!r}", TITLE_MAX_CHARS)
            for option in slot.options
        ]
        if slot.type == "choice" and not 2 <= len(options) <= SETUP_OPTIONS_MAX:
            raise invalid(
                f"The choice {slot.key!r} has 2 to {SETUP_OPTIONS_MAX} `options`."
            )
        if slot.type != "choice" and options:
            raise invalid(f"Only a choice has `options`; {slot.key!r} is not one.")
        if slot.type != "agent" and (slot.agent_key is not None or slot.auto_invite):
            raise invalid(
                f"Only an agent setup slot may set `agentKey` or `autoInvite`; "
                f"{slot.key!r} is a {slot.type!r}."
            )
        checked = {
            "key": slot.key,
            "type": slot.type,
            "label": require_text(
                slot.label, f"The label of {slot.key!r}", TITLE_MAX_CHARS
            ),
            "description": require_text(
                slot.description,
                f"The description of {slot.key!r}",
                DESCRIPTION_MAX_CHARS,
            ),
            "required": slot.required,
            "options": options,
            "placeholder": (
                require_text(
                    slot.placeholder,
                    f"The placeholder of {slot.key!r}",
                    TITLE_MAX_CHARS,
                )
                if slot.placeholder is not None
                else None
            ),
            **(
                {"agentKey": require_slug(slot.agent_key, f"agentKey of {slot.key!r}")}
                if slot.agent_key is not None
                else {}
            ),
            **({"autoInvite": True} if slot.auto_invite else {}),
        }
        if slot.key in settings:
            problem = setup_value_problem(checked, settings[slot.key])
            if problem is not None:
                raise invalid(f"`settings` starts {slot.key!r} wrong: {problem}")
        out.append(checked)
    return out


def _check_about(about: AboutPart | None, hosted: bool) -> dict[str, Any]:
    """`about` as it is stored: only the parts the manifest gives."""
    if about is None:
        return {}
    out: dict[str, Any] = {}
    if len(about.how_it_works) > HOW_IT_WORKS_MAX:
        raise invalid(f"`howItWorks` has at most {HOW_IT_WORKS_MAX} steps.")
    if about.how_it_works:
        out["howItWorks"] = [
            require_text(step, "A step of `howItWorks`", HOW_IT_WORKS_STEP_MAX_CHARS)
            for step in about.how_it_works
        ]
    if about.color is not None:
        out["color"] = about.color
    if about.cover is not None:
        if not hosted:
            raise invalid(
                "A cover image is a file of the package Switch hosts: leave "
                "`cover` out of a app that serves its own screens."
            )
        if not COVER_PATH.fullmatch(about.cover) or ".." in about.cover:
            raise invalid(
                "`cover` is the path of a PNG, JPEG or WebP image under the "
                "package's ui/ folder, such as `cover.png`."
            )
        out["cover"] = about.cover
    return out


def _check_relay_paths(paths: list[str], what: str) -> list[str]:
    """`paths`, each an absolute path the relay may match: a `/`, then no
    `..`, `//`, query or fragment."""
    if len(paths) > RELAY_PATHS_MAX:
        raise invalid(f"A app's store lists at most {RELAY_PATHS_MAX} {what}.")
    for path in paths:
        if (
            not path.startswith("/")
            or len(path) > RELAY_PATH_MAX_CHARS
            or any(bad in path for bad in ("..", "//", "?", "#", "\\"))
        ):
            raise invalid(
                f"{what.capitalize()} {path!r}: each is a path starting with /, "
                f"at most {RELAY_PATH_MAX_CHARS} characters, with no .., //, "
                "query or fragment."
            )
    return require_unique(list(paths), what[:-1] if what.endswith("s") else what)


def _check_urls(screens: ScreensPart | None) -> list[str]:
    if screens is None:
        return []
    if screens.hosted:
        if screens.urls is not None:
            raise invalid(
                "A app's screens are either hosted by Switch or served at "
                "`urls`, not both: leave `urls` out of hosted screens."
            )
        return []
    if screens.urls is None:
        raise invalid(
            "A app's screens name the `urls` they are served at, or say "
            '`"hosted": true` for Switch to serve them.'
        )
    if len(screens.urls) > MAX_CLIENT_APPS:
        raise invalid(
            f"A app's screens are served at most at {MAX_CLIENT_APPS} URLs."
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
        raise invalid(f"A app owns at most {ROOM_KINDS_MAX} room kinds.")
    for kind in rooms.kinds:
        try:
            require_room_kind(kind)
        except ValueError as error:
            raise invalid(f"Room kind {kind!r}: {error}") from error
    if len(rooms.actions) > ACTIONS_MAX:
        raise invalid(f"A app has at most {ACTIONS_MAX} actions.")
    require_unique([a.name for a in rooms.actions], "the action")
    return require_unique(list(rooms.kinds), "the room kind")


def _check_agents(agents: list[AgentPart]) -> list[dict[str, Any]]:
    if len(agents) > AGENTS_MAX:
        raise invalid(f"A app names at most {AGENTS_MAX} agents.")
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


def check_basics(manifest: AppManifest) -> Basics:
    slug = require_slug(manifest.slug, "The app's slug")
    if slug in RESERVED_SLUGS:
        raise invalid(
            f"A app cannot be called {slug!r}, which Switch's own routes "
            "use; pick another slug."
        )
    name = require_name(manifest.name)
    description = (
        require_text(manifest.description, "Its description", DESCRIPTION_MAX_CHARS)
        if manifest.description is not None
        else None
    )
    base_url: str | None = None
    item_types: list[dict[str, Any]] = []
    relay_url: str | None = None
    open_paths: list[str] = []
    self_checked_paths: list[str] = []
    kept = manifest.items is not None and manifest.items.store is not None
    if manifest.items is not None and kept:
        if (
            manifest.items.base_url is not None
            or manifest.items.relay_url is not None
            or manifest.items.open_paths
            or manifest.items.self_checked_paths
        ):
            raise invalid(
                'Items with `"store": "switch"` are kept by Switch and name '
                "only their `types`: leave out `baseUrl`, `relayUrl`, "
                "`openPaths` and `selfCheckedPaths`."
            )
        base_url = KEPT_STORE
        item_types = [
            t.as_json() for t in item_types_of(manifest.items.types, kept=True)
        ]
    elif manifest.items is not None:
        if manifest.items.base_url is None:
            raise invalid(
                "A app's items name the `baseUrl` of the store that keeps "
                'them, or say `"store": "switch"` for Switch to keep them.'
            )
        base_url = require_base_url(manifest.items.base_url)
        item_types = [
            t.as_json() for t in item_types_of(manifest.items.types, kept=False)
        ]
        if manifest.items.relay_url is not None:
            relay_url = require_base_url(manifest.items.relay_url)
        open_paths = _check_relay_paths(manifest.items.open_paths, "open paths")
        self_checked_paths = _check_relay_paths(
            manifest.items.self_checked_paths, "self-checked paths"
        )
    if len(json.dumps(manifest.settings)) > SETTINGS_MAX_BYTES:
        raise invalid(f"A app's settings are at most {SETTINGS_MAX_BYTES} bytes.")
    return Basics(
        slug=slug,
        name=name,
        description=description,
        base_url=base_url,
        item_types=item_types,
        relay_url=relay_url,
        open_paths=open_paths,
        self_checked_paths=self_checked_paths,
        urls=_check_urls(manifest.screens),
        room_kinds=_check_kinds(manifest.rooms),
        agents=_check_agents(manifest.agents),
        settings=manifest.settings,
        setup=_check_setup(manifest.setup, manifest.settings),
        about=_check_about(
            manifest.about, manifest.screens is not None and manifest.screens.hosted
        ),
        kept=kept,
        hosted=manifest.screens is not None and manifest.screens.hosted,
    )
