"""Packages: the versions of a plug-in whose screens Switch hosts.

A package is a zip with the plug-in's manifest, `plugin.json`, at its top
(saying `"screens": {"hosted": true}`) and its built web app under `ui/`,
`ui/index.html` among it. Instructions are written into the manifest: a
package has no `instructionsFile`.

Uploading one (`publish`) checks it as an install would, keeps the app's
files and writes a version, the next number for the manifest's slug. It
changes nothing that is live, and needs no plug-in to be installed: a first
version is uploaded, looked at where `hosted.py` serves it, and then made
live. Making a version live (`make_live`) installs the plug-in from that
version's manifest, or changes the installed one to it, and serves that
version's files from then on; going back to an older version is the same
call. A version that is live cannot be deleted.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from switch_core.db.models import PluginVersion, require_tenant_id
from switch_core.db.stores.plugin_file_store import (
    NewFile,
    PluginFileStore,
    PluginVersionStore,
    ui_owner,
)
from switch_core.db.stores.plugin_store import PluginStore
from switch_core.plugins.actions import check_manifest
from switch_core.plugins.apps_address import apps_url_unset
from switch_core.plugins.bundle import manifest_of
from switch_core.plugins.files import (
    PackedFile,
    content_type_of,
    refused,
    unzip,
    without_top_folder,
)
from switch_core.plugins.manifest import PluginError
from switch_core.plugins.service import Installed, declared_plugin

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from switch_core.plugins.service import Plugins

MANIFEST_FILE = "plugin.json"
UI_FOLDER = "ui/"
UI_INDEX = "ui/index.html"
NOTE_MAX_CHARS = 500


@dataclass(frozen=True)
class Publisher:
    """Who uploaded a version: a person, or an agent of theirs."""

    kind: Literal["user", "agent"]
    id: str
    name: str


@dataclass(frozen=True)
class Draft:
    """A slug with versions uploaded and no plug-in installed yet."""

    slug: str
    name: str
    versions: int
    latest: PluginVersion


def no_such_version(slug: str, version: int) -> PluginError:
    return PluginError(
        404, "NO_SUCH_VERSION", f"Plug-in {slug!r} has no version {version}."
    )


def _manifest_in(files: list[PackedFile]) -> dict[str, Any]:
    packed = next((file for file in files if file.path == MANIFEST_FILE), None)
    if packed is None:
        raise refused(
            f"The package has no {MANIFEST_FILE} at its top: a package is the "
            f"plug-in's manifest as {MANIFEST_FILE} and its built app under "
            f"{UI_FOLDER}."
        )
    try:
        raw = json.loads(packed.data.decode("utf-8"))
    except ValueError as error:
        raise refused(f"The package's {MANIFEST_FILE} is not JSON: {error}") from error
    if not isinstance(raw, dict):
        raise refused(f"The package's {MANIFEST_FILE} is not a JSON object.")
    items = raw.get("items")
    types = items.get("types") if isinstance(items, dict) else None
    agents = raw.get("agents")
    for entry in [
        *(types if isinstance(types, list) else []),
        *(agents if isinstance(agents, list) else []),
    ]:
        if isinstance(entry, dict) and "instructionsFile" in entry:
            raise refused(
                "A package's manifest has no `instructionsFile`: write the "
                "instructions into the manifest as `instructions`."
            )
    return raw


class PluginPackages:
    def __init__(self, *, plugins: Plugins, apps_url: str | None, max_bytes: int):
        self._plugins = plugins
        self._apps_url = apps_url
        self._max_bytes = max_bytes
        self._installed = PluginStore()
        self._versions = PluginVersionStore()
        self._files = PluginFileStore()

    @property
    def max_bytes(self) -> int:
        """The largest package taken, zipped or unpacked."""
        return self._max_bytes

    def preview_url(self, version: PluginVersion) -> str | None:
        """Where the version's screens are served, live or not; None with no
        apps address."""
        if self._apps_url is None:
            return None
        return self._plugins.version_preview_url(
            version.tenant_id, version.slug, version.version
        )

    async def publish(
        self, session: AsyncSession, data: bytes, *, note: str, publisher: Publisher
    ) -> PluginVersion:
        """Keep the package `data` as the next version of the plug-in its
        manifest names, in the session's workspace. Nothing live changes."""
        if self._apps_url is None:
            raise apps_url_unset("A package of a plug-in Switch hosts")
        note = note.strip()
        if len(note) > NOTE_MAX_CHARS:
            raise refused(f"A version's note is at most {NOTE_MAX_CHARS} characters.")
        files = without_top_folder(
            await asyncio.to_thread(unzip, data, self._max_bytes)
        )
        raw = _manifest_in(files)
        checked = check_manifest(manifest_of(raw))
        if self._plugins.is_declared(checked.slug):
            raise declared_plugin(checked.slug)
        if not checked.hosted:
            raise refused(
                f"The package's {MANIFEST_FILE} does not say "
                '`"screens": {"hosted": true}`: a package is for a plug-in '
                "whose screens Switch hosts."
            )
        stray = next(
            (
                file.path
                for file in files
                if file.path != MANIFEST_FILE and not file.path.startswith(UI_FOLDER)
            ),
            None,
        )
        if stray is not None:
            raise refused(
                f"The package holds {stray!r}: beside {MANIFEST_FILE} it holds "
                f"only the built app, under {UI_FOLDER}."
            )
        if all(file.path != UI_INDEX for file in files):
            raise refused(f"The package has no {UI_INDEX}.")
        ui = [
            NewFile(
                path=file.path[len(UI_FOLDER) :],
                content_type=content_type_of(file.path),
                data=file.data,
            )
            for file in files
            if file.path.startswith(UI_FOLDER)
        ]
        await self._files.lock(session)
        number = await self._versions.next_version(session, checked.slug)
        await self._files.put_version(session, ui_owner(checked.slug), number, ui)
        return await self._versions.create(
            session,
            PluginVersion(
                tenant_id=require_tenant_id(),
                slug=checked.slug,
                version=number,
                note=note,
                manifest=raw,
                files=len(ui),
                bytes=sum(len(file.data) for file in ui),
                published_by_kind=publisher.kind,
                published_by_id=publisher.id,
                published_by_name=publisher.name,
            ),
        )

    async def versions(self, session: AsyncSession, slug: str) -> list[PluginVersion]:
        """The versions uploaded for `slug`, newest first; none is no error,
        as a plug-in that hosts its own screens has none."""
        return await self._versions.list_for_slug(session, slug)

    async def live_version(self, session: AsyncSession, slug: str) -> int | None:
        plugin = await self._installed.get_by_slug(session, slug)
        return plugin.live_version if plugin is not None else None

    async def drafts(self, session: AsyncSession) -> list[Draft]:
        """The slugs with versions uploaded and no plug-in installed."""
        return [
            Draft(
                slug=latest.slug,
                name=str(latest.manifest.get("name", latest.slug)),
                versions=await self._versions.count_for_slug(session, latest.slug),
                latest=latest,
            )
            for latest in await self._versions.drafts(session)
        ]

    async def make_live(
        self, session: AsyncSession, slug: str, version: int, *, changed_by: str
    ) -> Installed:
        """Serve `version` of plug-in `slug`: install the plug-in from the
        version's manifest where there is none, change it to that manifest
        where there is. The caller commits, then calls `Plugins.written`."""
        await self._installed.lock(session)
        found = await self._versions.get(session, slug, version)
        if found is None:
            raise no_such_version(slug, version)
        manifest = manifest_of(found.manifest)
        if await self._installed.get_by_slug(session, slug) is None:
            installed = await self._plugins.install(
                session, manifest, created_by=changed_by
            )
        else:
            installed = await self._plugins.replace(
                session, slug, manifest, changed_by=changed_by
            )
        plugin = await self._installed.set_live_version(session, slug, version)
        assert plugin is not None, "the plug-in was just written, under the lock"
        return Installed(plugin=plugin, secret=installed.secret)

    async def delete_version(
        self, session: AsyncSession, slug: str, version: int
    ) -> None:
        """Delete a version that is not live, and its files."""
        await self._installed.lock(session)
        plugin = await self._installed.get_by_slug(session, slug)
        if plugin is not None and plugin.live_version == version:
            raise PluginError(
                409,
                "VERSION_LIVE",
                f"Version {version} of plug-in {slug!r} is the one live; make "
                "another live first, or remove the plug-in.",
            )
        if not await self._versions.delete(session, slug, version):
            raise no_such_version(slug, version)
        await self._files.delete_version(session, ui_owner(slug), version)
