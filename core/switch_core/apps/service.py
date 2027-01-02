"""Installing apps in a workspace, and finding what an action runs.

Every write is held to the rules `actions.check_manifest` checks, and to the
one that needs the workspace: no other app of the workspace owns one of
its room kinds. Writes in one workspace are serialised (`AppStore.lock`),
so two installs cannot both find a kind free.

A app with items shares a secret with Switch. Installing one, or giving a
app items it did not have, makes the secret and answers it, shown that
once; changing a app that already has a secret keeps it.

A app whose screens Switch hosts, or whose items Switch keeps, needs the
apps address (`apps_address.py`): its screens' one URL is on it, worked out
here as it is installed, and so is where people reach its items. With no apps
address such a app is refused.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from switch_core.apps.actions import check_manifest, template_text
from switch_core.apps.apps_address import (
    apps_url_unset,
    hosted_url,
    kept_url,
    preview_url,
)
from switch_core.apps.bundle import AppManifest, CheckedApp, setup_missing
from switch_core.apps.manifest import AppError
from switch_core.db.models import require_tenant_id
from switch_core.db.stores.app_store import AppStore
from switch_core.rooms_yaml import AppRun

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.apps.urls import InstalledAppUrls
    from switch_core.db.models import App
    from switch_core.keys import Keyring

SECRET_BYTES = 32


def new_secret() -> str:
    return secrets.token_urlsafe(SECRET_BYTES)


def no_such_app(slug: str) -> AppError:
    return AppError(
        404, "NO_SUCH_APP", f"There is no app {slug!r} in this workspace."
    )


@dataclass(frozen=True)
class Installed:
    """A app as an install or change left it, and its secret where this
    write made one: shown this once."""

    app: App
    secret: str | None


@dataclass(frozen=True)
class RunnableAction:
    """An action of an installed app, as a template run takes it."""

    app_slug: str
    name: str
    agents_may_run: bool
    # The template, as the YAML document the template engine runs.
    text: str
    # What a run is listed under.
    template_name: str
    run: AppRun


def app_run(app: App, action: str) -> AppRun:
    return AppRun(
        slug=app.slug,
        action=action,
        room_kinds=frozenset(app.room_kinds),
        apps=frozenset([app.slug] if app.base_url is not None else []),
    )


class Apps:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        keyring: Keyring,
        urls: InstalledAppUrls,
        apps_url: str | None,
        max_apps_per_workspace: int = 25,
    ) -> None:
        self.session_factory = session_factory
        self._keyring = keyring
        self._apps_url = apps_url
        self._urls = urls
        self._max_apps_per_workspace = max_apps_per_workspace
        self._apps = AppStore()

    def preview_url_template(self, app: App) -> str | None:
        """Where a version of the hosted app's screens is served, live or
        not, with `{version}` for its number; None for a app Switch does
        not host, or with no apps address."""
        if not app.hosted or self._apps_url is None:
            return None
        return preview_url(self._apps_url, app.tenant_id, app.slug, "{version}")

    def version_preview_url(self, tenant_id: str, slug: str, version: int) -> str:
        if self._apps_url is None:
            raise apps_url_unset("A hosted app")
        return preview_url(self._apps_url, tenant_id, slug, version)

    def _values(
        self, checked: CheckedApp, tenant_id: str, app_id: str
    ) -> dict[str, Any]:
        """The columns of app `app_id` in workspace `tenant_id`, the
        secret aside: hosted screens are served at their one address on the
        apps host, and a kept store is where people's browsers reach it there."""
        values = checked.values()
        if not checked.hosted and not checked.kept:
            return values
        if self._apps_url is None:
            raise apps_url_unset(
                f"App {checked.slug!r} has Switch "
                + (
                    "host its screens and keep its items"
                    if checked.hosted and checked.kept
                    else "host its screens"
                    if checked.hosted
                    else "keep its items"
                )
                + ", which"
            )
        if checked.hosted:
            values["urls"] = [hosted_url(self._apps_url, tenant_id, checked.slug)]
        if checked.kept:
            values["base_url"] = kept_url(self._apps_url, app_id)
        return values

    def written(self) -> None:
        """A app was installed, changed or removed and committed: the URLs
        this process holds are read again at the next question."""
        self._urls.forget()

    # ── Installing ──────────────────────────────────────────────────────────

    async def list_apps(self, session: AsyncSession) -> list[App]:
        return await self._apps.list_all(session)

    async def find(self, session: AsyncSession, slug: str) -> App | None:
        return await self._apps.get_by_slug(session, slug)

    async def get(self, session: AsyncSession, slug: str) -> App:
        app = await self._apps.get_by_slug(session, slug)
        if app is None:
            raise no_such_app(slug)
        return app

    async def install(
        self, session: AsyncSession, manifest: AppManifest, *, created_by: str
    ) -> Installed:
        checked = check_manifest(manifest)
        await self._apps.lock(session)
        if await self._apps.get_by_slug(session, checked.slug) is not None:
            raise AppError(
                409,
                "APP_EXISTS",
                f"There is already a app {checked.slug!r} in this workspace; "
                "change it with PUT, or remove it first.",
            )
        if self._max_apps_per_workspace > 0:
            existing = await self._apps.list_all(session)
            if len(existing) >= self._max_apps_per_workspace:
                raise AppError(
                    429,
                    "APP_LIMIT_REACHED",
                    f"This workspace already has the maximum of "
                    f"{self._max_apps_per_workspace} installed apps.",
                )
        await self._require_kinds_free(session, checked)
        secret = new_secret() if checked.has_store else None
        app_id = uuid.uuid4().hex
        app = await self._apps.put(
            session,
            new_id=app_id,
            slug=checked.slug,
            values={
                **self._values(checked, require_tenant_id(), app_id),
                "encrypted_secret": self._sealed(secret),
            },
            created_by=created_by,
        )
        return Installed(app=app, secret=None if checked.kept else secret)

    async def replace(
        self,
        session: AsyncSession,
        slug: str,
        manifest: AppManifest,
        *,
        changed_by: str,
    ) -> Installed:
        """Change the app to `manifest`. Its id stays, and so do its secret
        and the items it keeps; a app given items it did not have gets a
        secret, and one whose items are taken away loses its secret. Hosted
        screens keep serving the version that is live; screens no longer
        hosted have none."""
        checked = check_manifest(manifest)
        if checked.slug != slug:
            raise AppError(
                422,
                "SLUG_CHANGED",
                f"The manifest is app {checked.slug!r}, not {slug!r}; a "
                "app's slug does not change.",
            )
        await self._apps.lock(session)
        current = await self.get(session, slug)
        await self._require_kinds_free(session, checked)
        secret: str | None = None
        if not checked.has_store:
            encrypted: str | None = None
        elif current.encrypted_secret is not None:
            encrypted = current.encrypted_secret
        else:
            secret = new_secret()
            encrypted = self._sealed(secret)
        values = {
            **self._values(checked, require_tenant_id(), current.id),
            "encrypted_secret": encrypted,
        }
        if not checked.hosted:
            values["live_version"] = None
        app = await self._apps.put(
            session,
            new_id=current.id,
            slug=slug,
            values=values,
            created_by=changed_by,
        )
        return Installed(app=app, secret=None if checked.kept else secret)

    async def rotate_secret(self, session: AsyncSession, slug: str) -> Installed:
        current = await self.get(session, slug)
        if current.base_url is None:
            raise AppError(
                409,
                "NO_STORE",
                f"App {slug!r} keeps no items, so it shares no secret.",
            )
        secret = new_secret()
        app = await self._apps.set_secret(
            session, slug, self._keyring.encrypt(secret)
        )
        if app is None:
            raise no_such_app(slug)
        # Never reveal the internal kept-store signing secret to callers;
        # Switch signs and verifies kept-store passes internally.
        return Installed(app=app, secret=None if app.kept else secret)

    async def remove(self, session: AsyncSession, slug: str) -> None:
        """Remove the app, and with it every item it keeps in a room, the
        files Switch keeps for it and the versions of its package."""
        await self._apps.lock(session)
        if not await self._apps.delete(session, slug):
            raise no_such_app(slug)

    def _sealed(self, secret: str | None) -> str | None:
        return self._keyring.encrypt(secret) if secret is not None else None

    async def _require_kinds_free(
        self, session: AsyncSession, checked: CheckedApp
    ) -> None:
        for kind in checked.room_kinds:
            owner = await self._apps.owner_of_kind(session, kind)
            if owner is not None and owner.slug != checked.slug:
                raise self._kind_taken(checked.slug, kind, owner.slug)

    @staticmethod
    def _kind_taken(slug: str, kind: str, owner: str) -> AppError:
        return AppError(
            409,
            "ROOM_KIND_TAKEN",
            f"App {slug!r} names room kind {kind!r}, which app {owner!r} "
            "owns in this workspace; a kind belongs to one app.",
        )

    # ── Room kinds and actions ──────────────────────────────────────────────

    async def owner_of_kind(self, session: AsyncSession, kind: str) -> App | None:
        return await self._apps.owner_of_kind(session, kind)

    async def runnable(
        self, session: AsyncSession, slug: str, action_name: str
    ) -> RunnableAction:
        app = await self.get(session, slug)
        action = action_of(app, action_name)
        missing = setup_missing(app.setup, app.settings)
        if missing:
            raise AppError(
                409,
                "NEEDS_SETUP",
                f"{app.name} needs setup before it can start new rooms: "
                f"{', '.join(missing)}. A workspace admin fills it in under "
                "Apps, in the app's Settings.",
            )
        return RunnableAction(
            app_slug=app.slug,
            name=action["name"],
            agents_may_run=bool(action["agentsMayRun"]),
            text=template_text(action["template"]),
            template_name=f"{app.name}: {action['title']}",
            run=app_run(app, action["name"]),
        )


def action_of(app: App, name: str) -> dict[str, Any]:
    for action in app.actions:
        if action["name"] == name:
            return action
    raise AppError(
        404,
        "NO_SUCH_ACTION",
        f"App {app.slug!r} has no action {name!r}; it has "
        f"{', '.join(a['name'] for a in app.actions) or 'none'}.",
    )


def kind_refusal(kind: str, owner: App | None) -> AppError:
    """Why a room of `kind` cannot be made other than by its app's action."""
    if owner is None:
        return AppError(
            422,
            "NO_SUCH_ROOM_KIND",
            f"No app installed here owns room kind {kind!r}, so no room is of it.",
        )
    actions = ", ".join(a["name"] for a in owner.actions) or "none yet"
    return AppError(
        409,
        "ROOM_KIND_OF_APP",
        f"A room of kind {kind!r} is made only by an action of app "
        f"{owner.slug!r} ({actions}): run one with run_app_action, or "
        f"POST /gateway/apps/{owner.slug}/actions/<name>.",
    )


def manifest_json(app: App) -> dict[str, Any]:
    """The app as the manifest it was installed from, to change and
    install again."""
    out: dict[str, Any] = {"slug": app.slug, "name": app.name}
    if app.description is not None:
        out["description"] = app.description
    if app.kept:
        out["items"] = {"store": "switch", "types": list(app.item_types)}
    elif app.base_url is not None:
        items: dict[str, Any] = {
            "baseUrl": app.base_url,
            "types": list(app.item_types),
        }
        if app.relay_url is not None:
            items["relayUrl"] = app.relay_url
        if app.open_paths:
            items["openPaths"] = list(app.open_paths)
        if app.self_checked_paths:
            items["selfCheckedPaths"] = list(app.self_checked_paths)
        out["items"] = items
    if app.hosted:
        out["screens"] = {"hosted": True}
    elif app.urls:
        out["screens"] = {"urls": list(app.urls)}
    if app.room_kinds or app.actions:
        out["rooms"] = {
            "kinds": list(app.room_kinds),
            "actions": list(app.actions),
        }
    if app.agents:
        out["agents"] = list(app.agents)
    out["settings"] = dict(app.settings)
    if app.setup:
        out["setup"] = [
            {
                key: value
                for key, value in slot.items()
                if value not in (None, [], False)
            }
            for slot in app.setup
        ]
    if app.about:
        out["about"] = dict(app.about)
    return out
