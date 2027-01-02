"""Packages: the versions of a app whose screens Switch hosts.

A package is a zip with the app's manifest, `app.json`, at its top
(saying `"screens": {"hosted": true}`) and its built web app under `ui/`,
`ui/index.html` among it. Instructions are written into the manifest: a
package has no `instructionsFile`.

Uploading one (`publish`) checks it as an install would, keeps the app's
files and writes a version, the next number for the manifest's slug. It
changes nothing that is live, and needs no app to be installed: a first
version is uploaded, looked at where `hosted.py` serves it, and then made
live. Making a version live (`make_live`) installs the app from that
version's manifest, or changes the installed one to it, and serves that
version's files from then on; going back to an older version is the same
call. A version that is live cannot be deleted.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select

from switch_core.apps.actions import check_manifest
from switch_core.apps.apps_address import apps_url_unset
from switch_core.apps.bundle import (
    CheckedApp,
    manifest_of,
    setup_value_problem,
)
from switch_core.apps.files import (
    MAX_SINGLE_UI_FILE_BYTES,
    PackedFile,
    content_type_of,
    refused,
    unzip,
    without_top_folder,
    zipped,
)
from switch_core.apps.manifest import AppError, require_name
from switch_core.apps.object_storage import (
    ObjectStore,
    ObjectStoreError,
    new_package_source_key,
)
from switch_core.apps.preview_tickets import (
    PREVIEW_TICKET_SECONDS,
    TICKET_PARAM,
    PreviewClaims,
    sign_preview_ticket,
)
from switch_core.apps.service import Installed, no_such_app
from switch_core.db.models import (
    Agent,
    AppLook,
    AppVersion,
    OfficialAppBlob,
    OfficialAppFile,
    PendingAgentRequest,
    require_tenant_id,
)
from switch_core.db.stores.app_file_store import (
    AppFileStore,
    AppLookStore,
    AppVersionStore,
    NewFile,
    StoredFile,
    look_owner,
    ui_owner,
)
from switch_core.db.stores.app_store import AppStore

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from switch_core.apps.service import Apps
    from switch_core.db.models import App
    from switch_core.keys import Keyring

MANIFEST_FILE = "app.json"
UI_FOLDER = "ui/"
UI_INDEX = "ui/index.html"
SOURCE_FOLDER = "source/"
NOTE_MAX_CHARS = 500
_INT32_MAX = 2_147_483_647

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Publisher:
    """Who uploaded a version: a person, or an agent of theirs."""

    kind: Literal["user", "agent"]
    id: str
    name: str


@dataclass(frozen=True)
class Draft:
    """A slug with versions uploaded and no app installed yet."""

    slug: str
    name: str
    versions: int
    latest: AppVersion


@dataclass(frozen=True)
class Shown:
    """How a app is shown where apps are listed: what its manifest says,
    with what the workspace chose in its place."""

    name: str
    description: str | None
    how_it_works: list[str]
    color: str | None
    # Names the cover image as it is now, so a changed one is read afresh;
    # None where there is none.
    cover: str | None


def shown(
    *,
    name: str,
    description: str | None,
    about: Any,
    package_version: int | None,
    look: AppLook | None,
) -> Shown:
    """`name`, `description` and `about` as a manifest gives them, for the
    package version `package_version` (None for no package), under `look`."""
    about = about if isinstance(about, dict) else {}
    steps = about.get("howItWorks")
    color = about.get("color")
    cover = (
        f"v{package_version}"
        if isinstance(about.get("cover"), str) and package_version is not None
        else None
    )
    if look is not None:
        name = look.name or name
        if look.description is not None:
            description = look.description or None
        color = look.color or color
        if look.cover == "own":
            cover = f"own-{look.cover_version}"
        elif look.cover == "none":
            cover = None
    return Shown(
        name=name,
        description=description,
        how_it_works=[str(step) for step in steps] if isinstance(steps, list) else [],
        color=color if isinstance(color, str) else None,
        cover=cover,
    )


def _filled(
    setup: list[dict[str, Any]], settings: dict[str, Any], look: AppLook | None
) -> dict[str, Any]:
    """`settings` with what the workspace filled in for the entries of
    `setup` that still take it."""
    if look is None:
        return dict(settings)
    kept = {
        slot["key"]: look.setup[slot["key"]]
        for slot in setup
        if slot["key"] in look.setup
        and setup_value_problem(slot, look.setup[slot["key"]]) is None
    }
    return {**settings, **kept}


def _image_type(data: bytes) -> str | None:
    """The type of the image `data` starts as, by its first bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@dataclass(frozen=True)
class Brings:
    """What a app brings to a workspace, as a version's manifest says it
    or as the installed app has it: enough to say what making a version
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
    def of(cls, source: CheckedApp | App) -> Brings:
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
    the app as it is now (`installed` None where it would be installed,
    `live_version` None where none of its versions is live)."""

    version: AppVersion
    brings: Brings
    installed: Brings | None
    live_version: int | None


COVER_MAX_BYTES = 2 * 1024 * 1024
COVER_FILE = "cover"
TILE_COLORS = ("pink", "green", "blue", "yellow", "lilac")
DESCRIPTION_MAX_CHARS = 500


def no_such_version(slug: str, version: int) -> AppError:
    return AppError(
        404, "NO_SUCH_VERSION", f"App {slug!r} has no version {version}."
    )


def _manifest_in(files: list[PackedFile]) -> dict[str, Any]:
    packed = next((file for file in files if file.path == MANIFEST_FILE), None)
    if packed is None:
        raise refused(
            f"The package has no {MANIFEST_FILE} at its top: a package is the "
            f"app's manifest as {MANIFEST_FILE} and its built app under "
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


def compute_content_hash(manifest: dict[str, Any], ui_files: list[NewFile]) -> str:
    """Deterministic SHA-256 digest over canonical manifest JSON and sorted UI files."""
    hasher = hashlib.sha256()
    hasher.update(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    for file in sorted(ui_files, key=lambda f: f.path):
        file_digest = hashlib.sha256(file.data).hexdigest()
        hasher.update(f"\n{file.path}:{file_digest}".encode())
    return hasher.hexdigest()


class AppPackages:
    def __init__(
        self,
        *,
        apps: Apps,
        keyring: Keyring,
        apps_url: str | None,
        max_bytes: int,
        object_store: ObjectStore | None = None,
        max_versions_per_app: int = 20,
        max_workspace_blob_bytes: int = 250 * 1024 * 1024,
    ):
        self._apps = apps
        self._keyring = keyring
        self._apps_url = apps_url
        self._max_bytes = max_bytes
        self._object_store = object_store
        self._max_versions_per_app = max_versions_per_app
        self._max_workspace_blob_bytes = max_workspace_blob_bytes
        self._installed = AppStore()
        self._versions = AppVersionStore()
        self._files = AppFileStore()
        self._looks = AppLookStore()

    def require_apps_address(self) -> None:
        """Raises unless this server has the address hosted screens are
        served at, without which no package is taken."""
        if self._apps_url is None:
            raise apps_url_unset("A package of a app Switch hosts")

    @property
    def max_bytes(self) -> int:
        """The largest package taken, zipped or unpacked."""
        return self._max_bytes

    def preview_url(self, version: AppVersion) -> str | None:
        """Where the version's screens are served, live or not; None with no
        apps address."""
        if self._apps_url is None:
            return None
        return self._apps.version_preview_url(
            version.tenant_id, version.slug, version.version
        )

    def ticketed_preview_url(self, version: AppVersion) -> str | None:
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
        self,
        session: AsyncSession,
        data: bytes,
        *,
        note: str,
        publisher: Publisher,
        authorize_slug: Callable[[str], Awaitable[None]] | None = None,
    ) -> AppVersion:
        """Keep the package `data` as the next version of the app its
        manifest names, in the session's workspace. Nothing live changes."""
        self.require_apps_address()
        note = note.strip()
        if len(note) > NOTE_MAX_CHARS:
            raise refused(f"A version's note is at most {NOTE_MAX_CHARS} characters.")
        files = without_top_folder(
            await asyncio.to_thread(
                unzip,
                data,
                self._max_bytes,
                max_file_bytes=MAX_SINGLE_UI_FILE_BYTES,
            )
        )
        raw = _manifest_in(files)
        checked = await asyncio.to_thread(check_manifest, manifest_of(raw))
        if not checked.hosted:
            raise refused(
                f"The package's {MANIFEST_FILE} does not say "
                '`"screens": {"hosted": true}`: a package is for a app '
                "whose screens Switch hosts."
            )
        if authorize_slug is not None:
            await authorize_slug(checked.slug)
        stray = next(
            (
                file.path
                for file in files
                if file.path != MANIFEST_FILE
                and not file.path.startswith(UI_FOLDER)
                and not file.path.startswith(SOURCE_FOLDER)
            ),
            None,
        )
        if stray is not None:
            raise refused(
                f"The package holds {stray!r}: beside {MANIFEST_FILE} it holds "
                f"only the built app under {UI_FOLDER} and optionally its "
                f"source under {SOURCE_FOLDER}."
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
        source_files = [
            PackedFile(path=file.path[len(SOURCE_FOLDER) :], data=file.data)
            for file in files
            if file.path.startswith(SOURCE_FOLDER)
        ]
        content_hash = await asyncio.to_thread(compute_content_hash, raw, ui)
        tenant_id = require_tenant_id()
        source_object_key: str | None = None
        source_sha256: str | None = None
        source_bytes: int | None = None
        source_zip: bytes | None = (
            await asyncio.to_thread(zipped, source_files) if source_files else None
        )
        if source_zip is not None:
            source_bytes = len(source_zip)
            if self._object_store is not None:
                source_object_key = new_package_source_key(
                    self._object_store.prefix, tenant_id, checked.slug
                )
                try:
                    await self._object_store.put_bytes(
                        source_object_key,
                        source_zip,
                        content_type="application/zip",
                    )
                except ObjectStoreError as error:
                    raise AppError(
                        503,
                        "OBJECT_STORE_UNAVAILABLE",
                        f"Could not store the package's source: {error}",
                    ) from error
        await self._files.lock(session)
        ui_total = sum(len(file.data) for file in ui)
        added_db_bytes = ui_total + (
            len(source_zip)
            if source_zip is not None and source_object_key is None
            else 0
        )
        if self._max_workspace_blob_bytes > 0:
            used_bytes = await self._files.workspace_blob_bytes(session)
            if used_bytes + added_db_bytes > self._max_workspace_blob_bytes:
                if source_object_key is not None and self._object_store is not None:
                    try:
                        await self._object_store.delete_many([source_object_key])
                    except ObjectStoreError:
                        pass
                raise AppError(
                    413,
                    "WORKSPACE_STORAGE_LIMIT",
                    "This workspace has reached its hosted app storage limit. "
                    "Delete old app versions or unused apps and try again.",
                )
        if source_zip is not None and source_object_key is None:
            source_sha256 = await self._files.put_blob(session, source_zip)
        number = await self._versions.next_version(session, checked.slug)
        await self._files.put_version(session, ui_owner(checked.slug), number, ui)
        created = await self._versions.create(
            session,
            AppVersion(
                tenant_id=tenant_id,
                slug=checked.slug,
                version=number,
                note=note,
                manifest=raw,
                files=len(ui),
                bytes=ui_total,
                source_object_key=source_object_key,
                source_sha256=source_sha256,
                source_bytes=source_bytes,
                content_hash=content_hash,
                published_by_kind=publisher.kind,
                published_by_id=publisher.id,
                published_by_name=publisher.name,
            ),
        )
        await self._prune_old_versions(session, checked.slug, keep_version=number)
        return created

    async def _pending_approval_versions(
        self, session: AsyncSession, slug: str
    ) -> set[int]:
        """Versions of `slug` currently referenced by a pending `app_version_live`
        approval request."""
        rows = await session.scalars(
            select(PendingAgentRequest).where(
                PendingAgentRequest.tenant_id == require_tenant_id(),
                PendingAgentRequest.kind == "change",
                PendingAgentRequest.lapsed_at.is_(None),
            )
        )
        locked: set[int] = set()
        for req in rows:
            payload = req.payload
            action = payload.get("action") if isinstance(payload, dict) else None
            if (
                isinstance(action, dict)
                and action.get("kind") == "app_version_live"
                and action.get("slug") == slug
                and isinstance(action.get("version"), int)
            ):
                locked.add(action["version"])
        return locked

    async def _prune_old_versions(
        self, session: AsyncSession, slug: str, *, keep_version: int
    ) -> None:
        """Auto-prune oldest non-live, non-pending versions past the retention cap."""
        if self._max_versions_per_app <= 0:
            return
        versions = await self._versions.list_for_slug(session, slug)
        if len(versions) <= self._max_versions_per_app:
            return
        app = await self._installed.get_by_slug(session, slug)
        live = app.live_version if app is not None else None
        pending = await self._pending_approval_versions(session, slug)
        # `versions` is newest-first; protect live, pending, and just-uploaded.
        removable = [
            v
            for v in reversed(versions)
            if v.version != keep_version
            and v.version != live
            and v.version not in pending
        ]
        excess = len(versions) - self._max_versions_per_app
        pruned = False
        for old in removable[:excess]:
            if await self._versions.delete(session, slug, old.version):
                await self._files.delete_version(
                    session, ui_owner(slug), old.version
                )
                pruned = True
        if pruned:
            await self._files.sweep(session)

    async def cleanup_uncommitted_source(self, version: AppVersion) -> None:
        """Best-effort delete of an object uploaded for a version whose
        transaction was refused before commit."""
        if self._object_store is None or version.source_object_key is None:
            return
        try:
            await self._object_store.delete_many([version.source_object_key])
        except ObjectStoreError as error:
            logger.warning(
                "Could not remove uncommitted source object %s: %s",
                version.source_object_key,
                error,
            )

    async def version(
        self, session: AsyncSession, slug: str, version: int
    ) -> AppVersion | None:
        return await self._versions.get(session, slug, version)

    async def export_source(
        self, session: AsyncSession, slug: str, version: int | None = None
    ) -> tuple[AppVersion, bytes]:
        """Return `(version, archive)` — a studio-ready zip with the version's
        built `ui/*` files at root and its saved `source/*` files under
        `source/`. When `version` is None, uses the installed app's live
        version or else the newest uploaded version."""
        target: AppVersion | None
        if version is not None:
            target = await self._versions.get(session, slug, version)
            if target is None:
                raise no_such_version(slug, version)
        else:
            installed = await self._installed.get_by_slug(session, slug)
            if installed is not None and installed.live_version is not None:
                target = await self._versions.get(session, slug, installed.live_version)
            else:
                listed = await self._versions.list_for_slug(session, slug)
                target = listed[0] if listed else None
            if target is None:
                raise no_such_app(slug)
        if not target.has_source:
            raise AppError(
                404,
                "NO_SOURCE",
                f"Version {target.version} of app {slug!r} was uploaded without source.",
            )
        source_zip: bytes | None = None
        if target.source_object_key is not None:
            if self._object_store is None:
                raise AppError(
                    503,
                    "OBJECT_STORE_UNAVAILABLE",
                    "This version's source is in an object store, which is not configured.",
                )
            try:
                source_zip = await self._object_store.get_bytes(
                    target.source_object_key
                )
            except ObjectStoreError as error:
                raise AppError(
                    503,
                    "OBJECT_STORE_UNAVAILABLE",
                    f"Could not read the package's source: {error}",
                ) from error
        elif target.source_sha256 is not None:
            source_zip = await self._files.blob(session, target.source_sha256)
        if source_zip is None:
            raise AppError(
                404,
                "NO_SOURCE",
                f"Source for version {target.version} of app {slug!r} could not be found.",
            )
        ui_files = await self._files.all_of_version(
            session, ui_owner(slug), target.version
        )
        source_entries = await asyncio.to_thread(unzip, source_zip, self._max_bytes)
        packed: list[PackedFile] = []
        seen: set[str] = set()
        for ui_file in ui_files:
            if ui_file.path.startswith(SOURCE_FOLDER) or ui_file.path in seen:
                continue
            seen.add(ui_file.path)
            packed.append(PackedFile(path=ui_file.path, data=ui_file.data))
        for entry in source_entries:
            path = f"{SOURCE_FOLDER}{entry.path}"
            if path in seen:
                continue
            seen.add(path)
            packed.append(PackedFile(path=path, data=entry.data))
        return target, await asyncio.to_thread(zipped, packed)

    async def versions(self, session: AsyncSession, slug: str) -> list[AppVersion]:
        """The versions uploaded for `slug`, newest first; none is no error,
        as a app that hosts its own screens has none."""
        return await self._versions.list_for_slug(session, slug)

    async def first_version(
        self, session: AsyncSession, slug: str
    ) -> AppVersion | None:
        """The oldest version of `slug`, whose publisher made the app;
        None for a app with no package."""
        return await self._versions.first_for_slug(session, slug)

    async def made_by(
        self, session: AsyncSession, first: AppVersion | None, user_id: str
    ) -> bool:
        """Whether the person `user_id` made the app whose oldest version
        is `first`: they uploaded it, or an agent they own did."""
        if first is None:
            return False
        if first.published_by_kind == "user":
            return first.published_by_id == user_id
        agent = await session.get(Agent, first.published_by_id)
        return agent is not None and agent.owner_id == user_id

    async def first_versions_for_slugs(
        self, session: AsyncSession, slugs: list[str]
    ) -> dict[str, AppVersion]:
        return await self._versions.first_versions_for_slugs(session, slugs)

    async def versions_with_source(
        self, session: AsyncSession, pairs: list[tuple[str, int]]
    ) -> set[tuple[str, int]]:
        return await self._versions.versions_with_source(session, pairs)

    async def require_can_publish_slug(
        self, session: AsyncSession, slug: str, user_id: str
    ) -> None:
        """Refuse a non-admin from uploading a package for `slug` BEFORE any
        S3 write or version insert, if the slug belongs to someone else."""
        installed = await self._installed.get_by_slug(session, slug)
        first = await self.first_version(session, slug)
        if first is None:
            if installed is not None:
                raise AppError(
                    403,
                    "NOT_A_MANAGER",
                    f"There is already a app {slug!r} in this workspace, "
                    "which only a workspace admin can give a package. "
                    "Pick another slug for yours.",
                )
            return
        if not await self.made_by(session, first, user_id):
            raise AppError(
                403,
                "NOT_A_MANAGER",
                "Only a workspace admin or the person who made this app "
                "can do this.",
            )

    async def require_maker(
        self, session: AsyncSession, version: AppVersion, user_id: str
    ) -> None:
        """Refuse `version`, just kept and not yet committed, unless the
        person `user_id`, who is no admin, may give its slug a package: a
        slug nobody has used, or a app they made."""
        installed = await self._installed.get_by_slug(session, version.slug)
        if version.version == 1 and installed is not None:
            raise AppError(
                403,
                "NOT_A_MANAGER",
                f"There is already a app {version.slug!r} in this "
                "workspace, which only a workspace admin can give a package. "
                "Pick another slug for yours.",
            )
        first = await self.first_version(session, version.slug)
        if not await self.made_by(session, first, user_id):
            raise AppError(
                403,
                "NOT_A_MANAGER",
                "Only a workspace admin or the person who made this app "
                "can do this.",
            )

    async def cover(self, session: AsyncSession, slug: str) -> StoredFile | None:
        """The cover image of `slug`: the one the workspace gave it, else the
        live version's for an installed app and the newest version's for
        one not live yet. None where it has none."""
        look = await self._looks.get(session, slug)
        if look is not None and look.cover == "own":
            return await self._files.get(
                session, look_owner(slug), look.cover_version, COVER_FILE
            )
        app = await self._installed.get_by_slug(session, slug)
        if app is not None:
            path = app.about.get("cover")
            number = app.live_version
        else:
            versions = await self._versions.list_for_slug(session, slug)
            if not versions:
                raise no_such_app(slug)
            about = versions[0].manifest.get("about")
            path = about.get("cover") if isinstance(about, dict) else None
            number = versions[0].version
        if look is not None and look.cover == "none":
            return None
        if not isinstance(path, str) or number is None:
            return None
        stored = await self._files.get(session, ui_owner(slug), number, path)
        if stored is not None or app is None or app.official_slug is None:
            return stored
        row = (
            await session.execute(
                select(
                    OfficialAppFile.path,
                    OfficialAppFile.content_type,
                    OfficialAppFile.sha256,
                    OfficialAppBlob.data,
                )
                .join(OfficialAppBlob, OfficialAppBlob.sha256 == OfficialAppFile.sha256)
                .where(
                    OfficialAppFile.slug == app.official_slug,
                    OfficialAppFile.version == number,
                    OfficialAppFile.path == path,
                )
            )
        ).first()
        if row is None:
            return None
        return StoredFile(
            path=row.path,
            content_type=row.content_type,
            sha256=row.sha256,
            data=row.data,
        )

    async def looks(self, session: AsyncSession) -> dict[str, AppLook]:
        """What the workspace chose for how each app is shown, by slug."""
        return await self._looks.all_by_slug(session)

    async def look(self, session: AsyncSession, slug: str) -> AppLook | None:
        return await self._looks.get(session, slug)

    async def _changeable(self, session: AsyncSession, slug: str) -> App | None:
        """The installed app `slug`, or None for one with versions and
        none live. Raises for a slug with neither."""
        await self._installed.lock(session)
        app = await self._installed.get_by_slug(session, slug)
        if app is None and await self._versions.count_for_slug(session, slug) == 0:
            raise no_such_app(slug)
        return app

    async def change_look(
        self,
        session: AsyncSession,
        slug: str,
        *,
        name: str,
        description: str | None,
        color: str | None,
    ) -> AppLook:
        """Show `slug` under `name`, with `description` (None for none) and
        the tile colour `color` (None for its package's). They stay as
        versions are made live. An installed app takes the name and the
        description at once."""
        app = await self._changeable(session, slug)
        name = require_name(name)
        description = (description or "").strip()
        if len(description) > DESCRIPTION_MAX_CHARS:
            raise AppError(
                422,
                "INVALID_MANIFEST",
                f"A description is at most {DESCRIPTION_MAX_CHARS} characters.",
            )
        if color is not None and color not in TILE_COLORS:
            raise AppError(
                422,
                "INVALID_MANIFEST",
                f"A tile's colour is one of {', '.join(TILE_COLORS)}.",
            )
        look = await self._looks.ensure(session, slug)
        look.name = name
        look.description = description
        look.color = color
        if app is not None:
            app.name = name
            app.description = description or None
        await session.flush()
        return look

    async def follow_manifest(self, session: AsyncSession, slug: str) -> None:
        """Show `slug` under the name and description its manifest gives,
        after someone wrote the manifest by hand."""
        look = await self._looks.get(session, slug)
        if look is not None:
            look.name = None
            look.description = None
            await session.flush()

    async def setup_of(
        self, session: AsyncSession, slug: str
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """What app `slug` asks the workspace to fill in, and its settings
        as they are: the installed app's, or for one not live yet its
        newest version's with what the workspace already filled in."""
        app = await self._installed.get_by_slug(session, slug)
        if app is not None:
            return list(app.setup), dict(app.settings)
        versions = await self._versions.list_for_slug(session, slug)
        if not versions:
            raise no_such_app(slug)
        checked = check_manifest(manifest_of(versions[0].manifest))
        look = await self._looks.get(session, slug)
        return checked.setup, _filled(checked.setup, checked.settings, look)

    async def fill_setup(
        self, session: AsyncSession, slug: str, values: dict[str, Any]
    ) -> None:
        """Fill in `values`, by key, of what `slug` asks the workspace for.
        They stay as versions are made live, and an installed app's
        settings take them at once."""
        app = await self._changeable(session, slug)
        setup, _ = await self.setup_of(session, slug)
        slots = {slot["key"]: slot for slot in setup}
        for key, value in values.items():
            if key not in slots:
                raise AppError(
                    422,
                    "NO_SUCH_SETUP",
                    f"App {slug!r} asks for nothing called {key!r}.",
                )
            problem = setup_value_problem(slots[key], value)
            if problem is not None:
                raise AppError(422, "INVALID_SETUP", problem)
        look = await self._looks.ensure(session, slug)
        look.setup = {**look.setup, **values}
        if app is not None:
            app.settings = _filled(app.setup, app.settings, look)
        await session.flush()

    async def keep_choices(self, session: AsyncSession, app: App) -> None:
        """Put what the workspace filled in back over `app`'s settings,
        after its manifest was written anew."""
        look = await self._looks.get(session, app.slug)
        if look is not None:
            app.settings = _filled(app.setup, app.settings, look)
            await session.flush()

    async def set_cover(self, session: AsyncSession, slug: str, data: bytes) -> None:
        """Give `slug` the cover image `data`, in place of any it had."""
        await self._changeable(session, slug)
        if len(data) > COVER_MAX_BYTES:
            raise AppError(
                413,
                "COVER_TOO_LARGE",
                f"A cover image is at most {COVER_MAX_BYTES // (1024 * 1024)} MB.",
            )
        content_type = _image_type(data)
        if content_type is None:
            raise AppError(
                415, "NOT_AN_IMAGE", "A cover image is a PNG, a JPEG or a WebP."
            )
        look = await self._looks.ensure(session, slug)
        await self._files.delete_owner(session, look_owner(slug))
        look.cover = "own"
        look.cover_version += 1
        await self._files.put_version(
            session,
            look_owner(slug),
            look.cover_version,
            [NewFile(path=COVER_FILE, content_type=content_type, data=data)],
        )
        await session.flush()

    async def remove_cover(self, session: AsyncSession, slug: str) -> None:
        """Show `slug` with no cover image: its tile's colour instead."""
        await self._changeable(session, slug)
        look = await self._looks.ensure(session, slug)
        await self._files.delete_owner(session, look_owner(slug))
        look.cover = "none"
        await session.flush()

    async def discard(self, session: AsyncSession, slug: str) -> None:
        """Delete every version of `slug`, which has no app installed."""
        await self._installed.lock(session)
        if await self._installed.get_by_slug(session, slug) is not None:
            raise AppError(
                409,
                "APP_INSTALLED",
                f"App {slug!r} is installed: remove the app instead.",
            )
        if await self._versions.count_for_slug(session, slug) == 0:
            raise no_such_app(slug)
        await self._versions.delete_slug(session, slug)
        await self._looks.delete(session, slug)
        await self._files.delete_owner(session, ui_owner(slug))
        await self._files.delete_owner(session, look_owner(slug))

    async def is_installed(self, session: AsyncSession, slug: str) -> bool:
        return await self._installed.get_by_slug(session, slug) is not None

    async def live_version(self, session: AsyncSession, slug: str) -> int | None:
        app = await self._installed.get_by_slug(session, slug)
        return app.live_version if app is not None else None

    async def going_live(
        self, session: AsyncSession, slug: str, version: int
    ) -> GoingLive:
        """What `make_live` would do with `version` of `slug`, changing
        nothing."""
        found = await self._versions.get(session, slug, version)
        if found is None:
            raise no_such_version(slug, version)
        app = await self._installed.get_by_slug(session, slug)
        return GoingLive(
            version=found,
            brings=Brings.of(check_manifest(manifest_of(found.manifest))),
            installed=Brings.of(app) if app is not None else None,
            live_version=app.live_version if app is not None else None,
        )

    async def drafts(self, session: AsyncSession) -> list[Draft]:
        """The slugs with versions uploaded and no app installed."""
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
        """Serve `version` of app `slug`: install the app from the
        version's manifest where there is none, change it to that manifest
        where there is. The caller commits, then calls `Apps.written`."""
        await self._installed.lock(session)
        if version < 1 or version > _INT32_MAX:
            raise no_such_version(slug, version)
        found = await self._versions.get(session, slug, version)
        if found is None:
            raise no_such_version(slug, version)
        manifest = manifest_of(found.manifest)
        if await self._installed.get_by_slug(session, slug) is None:
            installed = await self._apps.install(
                session, manifest, created_by=changed_by
            )
        else:
            installed = await self._apps.replace(
                session, slug, manifest, changed_by=changed_by
            )
        app = await self._installed.set_live_version(session, slug, version)
        assert app is not None, "the app was just written, under the lock"
        look = await self._looks.get(session, slug)
        if look is not None:
            app.name = look.name or app.name
            if look.description is not None:
                app.description = look.description or None
            app.settings = _filled(app.setup, app.settings, look)
            await session.flush()
        return Installed(app=app, secret=installed.secret)

    async def delete_version(
        self, session: AsyncSession, slug: str, version: int
    ) -> None:
        """Delete a version that is not live, and its files."""
        await self._installed.lock(session)
        if version < 1 or version > _INT32_MAX:
            raise no_such_version(slug, version)
        app = await self._installed.get_by_slug(session, slug)
        if app is not None and app.live_version == version:
            raise AppError(
                409,
                "VERSION_LIVE",
                f"Version {version} of app {slug!r} is the one live; make "
                "another live first, or remove the app.",
            )
        if version in await self._pending_approval_versions(session, slug):
            raise AppError(
                409,
                "PENDING_APPROVAL",
                f"Version {version} of app {slug!r} has a pending approval "
                "to go live; resolve that request before deleting it.",
            )
        if not await self._versions.delete(session, slug, version):
            raise no_such_version(slug, version)
        await self._files.delete_version(session, ui_owner(slug), version)
