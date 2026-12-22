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
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from switch_core.db.models import PluginVersion, require_tenant_id
from switch_core.db.stores.plugin_file_store import (
    NewFile,
    PluginFileStore,
    PluginVersionStore,
    StoredFile,
    ui_owner,
)
from switch_core.db.stores.plugin_store import PluginStore
from switch_core.plugins.actions import check_manifest
from switch_core.plugins.apps_address import apps_url_unset
from switch_core.plugins.bundle import CheckedPlugin, manifest_of
from switch_core.plugins.files import (
    PackedFile,
    content_type_of,
    refused,
    unzip,
    without_top_folder,
)
from switch_core.plugins.manifest import PluginError
from switch_core.plugins.preview_tickets import (
    PREVIEW_TICKET_SECONDS,
    TICKET_PARAM,
    PreviewClaims,
    sign_preview_ticket,
)
from switch_core.plugins.service import Installed, declared_plugin, no_such_plugin

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from switch_core.db.models import Plugin
    from switch_core.keys import Keyring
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


@dataclass(frozen=True)
class Brings:
    """What a plug-in brings to a workspace, as a version's manifest says it
    or as the installed plug-in has it: enough to say what making a version
    live changes."""

    item_types: tuple[str, ...]
    room_kinds: tuple[str, ...]
    actions: tuple[str, ...]
    hosted: bool
    # Switch keeps its items.
    kept: bool
    # Where its own store is; None for one Switch keeps, or no items.
    store_url: str | None

    @classmethod
    def of(cls, source: CheckedPlugin | Plugin) -> Brings:
        return cls(
            item_types=tuple(t["name"] for t in source.item_types),
            room_kinds=tuple(source.room_kinds),
            actions=tuple(a["name"] for a in source.actions),
            hosted=source.hosted,
            kept=source.kept,
            store_url=None if source.kept else source.base_url,
        )


@dataclass(frozen=True)
class GoingLive:
    """What making a version live would do: the version, what it brings, and
    the plug-in as it is now (`installed` None where it would be installed,
    `live_version` None where none of its versions is live)."""

    version: PluginVersion
    brings: Brings
    installed: Brings | None
    live_version: int | None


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
    def __init__(
        self,
        *,
        plugins: Plugins,
        keyring: Keyring,
        apps_url: str | None,
        max_bytes: int,
    ):
        self._plugins = plugins
        self._keyring = keyring
        self._apps_url = apps_url
        self._max_bytes = max_bytes
        self._installed = PluginStore()
        self._versions = PluginVersionStore()
        self._files = PluginFileStore()

    def require_apps_address(self) -> None:
        """Raises unless this server has the address hosted screens are
        served at, without which no package is taken."""
        if self._apps_url is None:
            raise apps_url_unset("A package of a plug-in Switch hosts")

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

    def ticketed_preview_url(self, version: PluginVersion) -> str | None:
        """`preview_url` with a ticket that opens it for an hour, for a
        workspace admin, who may not be signed in on the apps address."""
        url = self.preview_url(version)
        if url is None:
            return None
        ticket = sign_preview_ticket(
            self._keyring,
            PreviewClaims(
                tenant=version.tenant_id,
                slug=version.slug,
                version=version.version,
                exp=int(time.time()) + PREVIEW_TICKET_SECONDS,
            ),
        )
        return f"{url}?{TICKET_PARAM}={ticket}"

    async def publish(
        self, session: AsyncSession, data: bytes, *, note: str, publisher: Publisher
    ) -> PluginVersion:
        """Keep the package `data` as the next version of the plug-in its
        manifest names, in the session's workspace. Nothing live changes."""
        self.require_apps_address()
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
        cover = checked.about.get("cover")
        if cover is not None and all(file.path != UI_FOLDER + cover for file in files):
            raise refused(
                f"The package's {MANIFEST_FILE} names the cover image {cover!r}, "
                f"and the package has no {UI_FOLDER}{cover}."
            )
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

    async def first_version(
        self, session: AsyncSession, slug: str
    ) -> PluginVersion | None:
        """The oldest version of `slug`, whose publisher made the plug-in;
        None for a plug-in with no package."""
        return await self._versions.first_for_slug(session, slug)

    async def cover(self, session: AsyncSession, slug: str) -> StoredFile | None:
        """The cover image of `slug`: the live version's for an installed
        plug-in, the newest version's for one not live yet. None where it has
        none."""
        plugin = await self._installed.get_by_slug(session, slug)
        if plugin is not None:
            path = plugin.about.get("cover")
            number = plugin.live_version
        else:
            versions = await self._versions.list_for_slug(session, slug)
            if not versions:
                raise no_such_plugin(slug)
            about = versions[0].manifest.get("about")
            path = about.get("cover") if isinstance(about, dict) else None
            number = versions[0].version
        if not isinstance(path, str) or number is None:
            return None
        return await self._files.get(session, ui_owner(slug), number, path)

    async def discard(self, session: AsyncSession, slug: str) -> None:
        """Delete every version of `slug`, which has no plug-in installed."""
        await self._installed.lock(session)
        if await self._installed.get_by_slug(session, slug) is not None:
            raise PluginError(
                409,
                "PLUGIN_INSTALLED",
                f"Plug-in {slug!r} is installed: remove the plug-in instead.",
            )
        if await self._versions.count_for_slug(session, slug) == 0:
            raise no_such_plugin(slug)
        await self._versions.delete_slug(session, slug)
        await self._files.delete_owner(session, ui_owner(slug))

    async def live_version(self, session: AsyncSession, slug: str) -> int | None:
        plugin = await self._installed.get_by_slug(session, slug)
        return plugin.live_version if plugin is not None else None

    async def going_live(
        self, session: AsyncSession, slug: str, version: int
    ) -> GoingLive:
        """What `make_live` would do with `version` of `slug`, changing
        nothing."""
        found = await self._versions.get(session, slug, version)
        if found is None:
            raise no_such_version(slug, version)
        plugin = await self._installed.get_by_slug(session, slug)
        return GoingLive(
            version=found,
            brings=Brings.of(check_manifest(manifest_of(found.manifest))),
            installed=Brings.of(plugin) if plugin is not None else None,
            live_version=plugin.live_version if plugin is not None else None,
        )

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
