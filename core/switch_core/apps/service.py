"""Installing apps in a workspace, keeping the declared ones in every
workspace, and finding what an action runs.

Every write is held to the rules `manifest.check_manifest` checks, and to
the two that need the workspace: each plugin the app names is one of the
workspace's, and no other app of the workspace owns one of its room kinds
(nor a declared app, which every workspace has or is about to). Writes in
one workspace are serialised (`AppStore.lock`), so two installs cannot both
find a kind free.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from switch_core.apps.declared import SETTING
from switch_core.apps.manifest import AppError, AppManifest, CheckedApp
from switch_core.apps.templates import check_manifest, template_text
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.app_store import AppStore
from switch_core.db.stores.plugin_store import PluginStore
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.rooms_yaml import AppRun

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.apps.urls import InstalledAppUrls
    from switch_core.db.models import App

logger = logging.getLogger(__name__)


def no_such_app(slug: str) -> AppError:
    return AppError(404, "NO_SUCH_APP", f"There is no app {slug!r} in this workspace.")


def declared_app(slug: str) -> AppError:
    return AppError(
        409,
        "APP_DECLARED",
        f"App {slug!r} is installed by this server's configuration ({SETTING}), "
        "which keeps it in every workspace as it says; change it there.",
    )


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
        plugins=frozenset(app.plugins),
    )


class Apps:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        declared: list[AppManifest],
        urls: InstalledAppUrls,
    ) -> None:
        self.session_factory = session_factory
        self._declared: dict[str, CheckedApp] = {}
        for manifest in declared:
            try:
                checked = check_manifest(manifest)
            except AppError as error:
                raise ValueError(
                    f"{SETTING}: app {manifest.slug!r}: {error.message}"
                ) from error
            self._declared[checked.slug] = checked
        self._declared_kinds = {
            kind: app.slug for app in self._declared.values() for kind in app.room_kinds
        }
        self._urls = urls
        self._apps = AppStore()
        self._plugins = PluginStore()

    def is_declared(self, slug: str) -> bool:
        return slug in self._declared

    def written(self) -> None:
        """An app was installed, changed or removed and committed: the URLs
        this process holds are read again at the next question."""
        self._urls.forget()

    # ── Apps declared in configuration ──────────────────────────────────────

    async def declare_in(self, tenant_id: str) -> None:
        """Keep every declared app in the workspace, created where it is
        missing and brought up to its declaration where it differs. Run after
        the declared plugins, which a declared app may name."""
        # An organization installing an app for all its workspaces would hook
        # in here, beside the declared apps.
        if not self._declared:
            return
        async with tenant_session(self.session_factory, tenant_id) as session:
            await self._apps.lock(session)
            for checked in self._declared.values():
                await self._require_in_workspace(session, checked)
                existing = await self._apps.get_by_slug(session, checked.slug)
                if existing is not None and existing.created_by is not None:
                    logger.warning(
                        "App %r in workspace %s was installed by an admin; it is "
                        "declared in %s, so it now takes the declared manifest",
                        checked.slug,
                        tenant_id,
                        SETTING,
                    )
                await self._apps.put(
                    session,
                    new_id=uuid.uuid4().hex,
                    slug=checked.slug,
                    values=checked.values(),
                    created_by=None,
                )
            await session.commit()
        self.written()

    async def declare_everywhere(self) -> None:
        """`declare_in` for every workspace there is."""
        if not self._declared:
            return
        tenant_ids = await all_tenant_ids(self.session_factory)
        for tenant_id in tenant_ids:
            await self.declare_in(tenant_id)
        logger.info(
            "Declared apps %s kept in %d workspace(s)",
            ", ".join(sorted(self._declared)),
            len(tenant_ids),
        )

    # ── Installing ──────────────────────────────────────────────────────────

    async def list_apps(self, session: AsyncSession) -> list[App]:
        return await self._apps.list_all(session)

    async def get(self, session: AsyncSession, slug: str) -> App:
        app = await self._apps.get_by_slug(session, slug)
        if app is None:
            raise no_such_app(slug)
        return app

    async def install(
        self, session: AsyncSession, manifest: AppManifest, *, created_by: str
    ) -> App:
        if self.is_declared(manifest.slug):
            raise declared_app(manifest.slug)
        checked = check_manifest(manifest)
        await self._apps.lock(session)
        if await self._apps.get_by_slug(session, checked.slug) is not None:
            raise AppError(
                409,
                "APP_EXISTS",
                f"There is already an app {checked.slug!r} in this workspace; "
                "change it with PUT, or remove it first.",
            )
        await self._require_in_workspace(session, checked)
        return await self._apps.put(
            session,
            new_id=uuid.uuid4().hex,
            slug=checked.slug,
            values=checked.values(),
            created_by=created_by,
        )

    async def replace(
        self,
        session: AsyncSession,
        slug: str,
        manifest: AppManifest,
        *,
        changed_by: str,
    ) -> App:
        if self.is_declared(slug):
            raise declared_app(slug)
        checked = check_manifest(manifest)
        if checked.slug != slug:
            raise AppError(
                422,
                "SLUG_CHANGED",
                f"The manifest is app {checked.slug!r}, not {slug!r}; an app's slug "
                "does not change.",
            )
        await self._apps.lock(session)
        await self.get(session, slug)
        await self._require_in_workspace(session, checked)
        return await self._apps.put(
            session,
            new_id=uuid.uuid4().hex,
            slug=slug,
            values=checked.values(),
            created_by=changed_by,
        )

    async def remove(self, session: AsyncSession, slug: str) -> None:
        if self.is_declared(slug):
            raise declared_app(slug)
        await self._apps.lock(session)
        if not await self._apps.delete(session, slug):
            raise no_such_app(slug)

    async def _require_in_workspace(
        self, session: AsyncSession, checked: CheckedApp
    ) -> None:
        for plugin in checked.plugins:
            if await self._plugins.get_by_slug(session, plugin) is None:
                raise AppError(
                    422,
                    "NO_SUCH_PLUGIN",
                    f"App {checked.slug!r} names plugin {plugin!r}, which is not "
                    "one of this workspace's plugins.",
                )
        for kind in checked.room_kinds:
            declared_by = self._declared_kinds.get(kind)
            if declared_by is not None and declared_by != checked.slug:
                raise self._kind_taken(checked.slug, kind, declared_by)
            owner = await self._apps.owner_of_kind(session, kind)
            if owner is not None and owner.slug != checked.slug:
                raise self._kind_taken(checked.slug, kind, owner.slug)

    @staticmethod
    def _kind_taken(slug: str, kind: str, owner: str) -> AppError:
        return AppError(
            409,
            "ROOM_KIND_TAKEN",
            f"App {slug!r} names room kind {kind!r}, which app {owner!r} owns in "
            "this workspace; a kind belongs to one app.",
        )

    # ── Room kinds and actions ──────────────────────────────────────────────

    async def owner_of_kind(self, session: AsyncSession, kind: str) -> App | None:
        return await self._apps.owner_of_kind(session, kind)

    async def runnable(
        self, session: AsyncSession, slug: str, action_name: str
    ) -> RunnableAction:
        app = await self.get(session, slug)
        action = action_of(app, action_name)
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
