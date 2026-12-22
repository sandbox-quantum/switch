"""Plug-ins a deployment declares in its configuration (`SWITCH_PLUGINS`).

A deployment whose database is rebuilt on every release, or that runs its
plug-ins beside Switch, cannot have an admin install them and copy a secret
shown once. It declares them instead, as a JSON list of plug-in manifests
(`bundle.PluginManifest`), each with `secretEnv` where it has items:

    SWITCH_PLUGINS='[{"slug": "playground", "name": "Design playground",
                      "items": {"baseUrl": "https://designs.example.com",
                                "types": [...]},
                      "screens": {"urls": ["https://playground.example.com/"]},
                      "rooms": {"kinds": ["design"], "actions": [...]},
                      "secretEnv": "SWITCH_PLUGIN_SECRET_PLAYGROUND"}]'

`secretEnv` names the environment variable holding the shared secret, so the
secret comes from wherever the deployment keeps secrets rather than from the
JSON. Everything but the actions' templates is checked when the configuration
is read, by the rules an install is held to; the templates when the server
builds its plug-ins (`service.Plugins`). A bad declaration stops the server.

Switch keeps a declared plug-in in every workspace, under the same slug and
with the same secret (`Plugins.declare_everywhere`, at start and when a
workspace is created), so one service serves every workspace. A declared
plug-in cannot be changed, removed or given a new secret through the gateway:
the configuration would put it back as it was at the next start.
"""

from __future__ import annotations

import os

from pydantic import Field, PrivateAttr, model_validator

from switch_core.plugins.bundle import PluginManifest, check_basics
from switch_core.plugins.manifest import PluginError

SETTING = "SWITCH_PLUGINS"


class DeclaredPlugin(PluginManifest):
    """One entry of `SWITCH_PLUGINS`, checked, with its secret read from the
    environment variable it names."""

    secret_env: str | None = Field(default=None, alias="secretEnv")
    _secret: str | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _check(self) -> DeclaredPlugin:
        try:
            check_basics(self)
        except PluginError as error:
            raise ValueError(
                f"{SETTING}: plug-in {self.slug!r}: {error.message}"
            ) from error
        if self.screens is not None and self.screens.hosted:
            raise ValueError(
                f"{SETTING}: plug-in {self.slug!r} asks for hosted screens, "
                "which a declared plug-in cannot have: a hosted plug-in's "
                "package is uploaded in each workspace. Name the `urls` its "
                "screens are served at, or install it from the dashboard."
            )
        if self.items is None:
            if self.secret_env is not None:
                raise ValueError(
                    f"{SETTING}: plug-in {self.slug!r} keeps no items, so it "
                    "shares no secret: leave out `secretEnv`."
                )
            return self
        if not self.secret_env:
            raise ValueError(
                f"{SETTING}: plug-in {self.slug!r} keeps items but names no "
                "`secretEnv`, the environment variable holding its shared secret."
            )
        secret = os.environ.get(self.secret_env, "")
        if not secret.strip():
            raise ValueError(
                f"{SETTING}: plug-in {self.slug!r} takes its shared secret from "
                f"{self.secret_env}, which is not set or is empty."
            )
        self._secret = secret
        return self

    @property
    def secret(self) -> str | None:
        """The shared secret; None for a plug-in that keeps no items."""
        return self._secret

    def manifest(self) -> PluginManifest:
        """The declaration as the manifest an admin would install."""
        return PluginManifest.model_validate(
            self.model_dump(by_alias=True, exclude={"secret_env"})
        )


def check_declared_plugins(declared: list[DeclaredPlugin]) -> list[DeclaredPlugin]:
    """`declared`, when no slug is declared twice and no room kind belongs
    to two plug-ins."""
    slugs: set[str] = set()
    kinds: dict[str, str] = {}
    for plugin in declared:
        if plugin.slug in slugs:
            raise ValueError(f"{SETTING} declares plug-in {plugin.slug!r} twice.")
        slugs.add(plugin.slug)
        for kind in plugin.rooms.kinds if plugin.rooms is not None else []:
            if kind in kinds:
                raise ValueError(
                    f"{SETTING}: room kind {kind!r} belongs to both plug-in "
                    f"{kinds[kind]!r} and plug-in {plugin.slug!r}."
                )
            kinds[kind] = plugin.slug
    return declared
