"""Apps a deployment installs from its configuration (`SWITCH_APPS`).

A JSON list of app manifests, each as a workspace admin would install it
(`manifest.AppManifest`):

    SWITCH_APPS='[{"slug": "playground", "name": "Design playground",
                   "urls": ["https://switch.example.com/playground/"],
                   "roomKinds": ["design"], "plugins": ["design-store"],
                   "settings": {}, "actions": [...]}]'

Each is checked when the configuration is read, by the rules an install
is held to that need neither the workspace nor the template engine, and its
actions' templates when the server builds its apps (`service.Apps`); a bad
entry stops the server either way. Switch
keeps a declared app in every workspace (`service.Apps.declare_everywhere`,
at start and when a workspace is created), after the declared plugins, which
its `plugins` may name. A declared app cannot be changed or removed through
the gateway: the configuration would put it back as it was at the next
start.
"""

from __future__ import annotations

from switch_core.apps.manifest import AppManifest, check_basics

SETTING = "SWITCH_APPS"


def check_declared_apps(declared: list[AppManifest]) -> list[AppManifest]:
    """`declared`, when every app passes `check_basics`, no slug is
    declared twice and no room kind belongs to two apps."""
    slugs: set[str] = set()
    kinds: dict[str, str] = {}
    for manifest in declared:
        try:
            checked = check_basics(manifest)
        except ValueError as error:
            raise ValueError(f"{SETTING}: app {manifest.slug!r}: {error}") from error
        if checked.slug in slugs:
            raise ValueError(f"{SETTING} declares app {checked.slug!r} twice.")
        slugs.add(checked.slug)
        for kind in checked.room_kinds:
            if kind in kinds:
                raise ValueError(
                    f"{SETTING}: room kind {kind!r} belongs to both app "
                    f"{kinds[kind]!r} and app {checked.slug!r}."
                )
            kinds[kind] = checked.slug
    return declared
