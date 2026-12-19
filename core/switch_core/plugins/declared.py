"""Plugins a deployment declares in its configuration (`SWITCH_PLUGINS`).

A deployment whose database is rebuilt on every release, or that runs its
plugins beside Switch, cannot have an admin register them and copy a secret
shown once. It declares them instead, as a JSON list:

    SWITCH_PLUGINS='[{"slug": "design-store", "name": "Design store",
                      "baseUrl": "https://designs.example.com",
                      "itemTypes": [{"name": "design", "instructions": "...",
                                     "accesses": ["read", "write"]}],
                      "secretEnv": "SWITCH_PLUGIN_SECRET_DESIGN_STORE"}]'

`secretEnv` names the environment variable holding the shared secret, so the
secret comes from wherever the deployment keeps secrets rather than from the
JSON. Everything is checked when the configuration is read, by the rules a
registration is held to, and a bad declaration stops the server.

Switch keeps a declared plugin in every workspace, under the same slug and
with the same secret (`RoomItems.declare_everywhere`, at start and when a
workspace is created), so one service serves every workspace. A declared
plugin cannot be removed or given a new secret through the gateway: the
configuration would put it back as it was at the next start.
"""

from __future__ import annotations

import os
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from switch_core.plugins.manifest import (
    ItemType,
    PluginError,
    item_types_of,
    require_base_url,
    require_name,
    require_slug,
)

SETTING = "SWITCH_PLUGINS"


class DeclaredItemType(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    instructions: str
    accesses: list[str]


class DeclaredPlugin(BaseModel):
    """One entry of `SWITCH_PLUGINS`, checked, with its secret read from the
    environment variable it names."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    slug: str
    name: str
    base_url: str = Field(alias="baseUrl")
    item_types: list[DeclaredItemType] = Field(alias="itemTypes")
    secret_env: str = Field(alias="secretEnv")
    _secret: str = PrivateAttr()

    @model_validator(mode="after")
    def _check(self) -> DeclaredPlugin:
        try:
            require_slug(self.slug, "Plugin")
            require_name(self.name)
            require_base_url(self.base_url)
            item_types_of(self._raw_item_types())
        except PluginError as error:
            raise ValueError(
                f"{SETTING}: plugin {self.slug!r}: {error.message}"
            ) from error
        if not self.secret_env:
            raise ValueError(
                f"{SETTING}: plugin {self.slug!r} names no `secretEnv`, the "
                "environment variable holding its shared secret."
            )
        secret = os.environ.get(self.secret_env, "")
        if not secret.strip():
            raise ValueError(
                f"{SETTING}: plugin {self.slug!r} takes its shared secret from "
                f"{self.secret_env}, which is not set or is empty."
            )
        self._secret = secret
        return self

    def _raw_item_types(self) -> list[dict[str, Any]]:
        return [entry.model_dump() for entry in self.item_types]

    @property
    def secret(self) -> str:
        return self._secret

    @property
    def display_name(self) -> str:
        return require_name(self.name)

    def checked_item_types(self) -> list[ItemType]:
        return item_types_of(self._raw_item_types())


def check_declared_plugins(declared: list[DeclaredPlugin]) -> list[DeclaredPlugin]:
    """`declared`, when no slug is declared twice."""
    seen: set[str] = set()
    for plugin in declared:
        if plugin.slug in seen:
            raise ValueError(f"{SETTING} declares plugin {plugin.slug!r} twice.")
        seen.add(plugin.slug)
    return declared
