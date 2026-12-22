"""Installing plug-ins in a workspace, keeping the declared ones in every
workspace, and finding what an action runs.

Every write is held to the rules `actions.check_manifest` checks, and to the
one that needs the workspace: no other plug-in of the workspace owns one of
its room kinds (nor a declared plug-in, which every workspace has or is about
to). Writes in one workspace are serialised (`PluginStore.lock`), so two
installs cannot both find a kind free.

A plug-in with items shares a secret with Switch. Installing one, or giving a
plug-in items it did not have, makes the secret and answers it, shown that
once; changing a plug-in that already has a secret keeps it.

A plug-in whose screens Switch hosts, or whose items Switch keeps, needs the
apps address (`apps_address.py`): its screens' one URL is on it, worked out
here as it is installed, and so is where people reach its items. With no apps
address such a plug-in is refused.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from switch_core.db.models import require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.plugin_store import PluginStore
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.plugins.actions import check_manifest, template_text
from switch_core.plugins.apps_address import SETTING as APPS_SETTING
from switch_core.plugins.apps_address import (
    apps_url_unset,
    hosted_url,
    kept_url,
    preview_url,
)
from switch_core.plugins.bundle import CheckedPlugin, PluginManifest, setup_missing
from switch_core.plugins.declared import SETTING
from switch_core.plugins.manifest import PluginError
from switch_core.rooms_yaml import PluginRun

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.db.models import Plugin
    from switch_core.keys import Keyring
    from switch_core.plugins.declared import DeclaredPlugin
    from switch_core.plugins.urls import InstalledAppUrls

logger = logging.getLogger(__name__)

SECRET_BYTES = 32


def new_secret() -> str:
    return secrets.token_urlsafe(SECRET_BYTES)


def no_such_plugin(slug: str) -> PluginError:
    return PluginError(
        404, "NO_SUCH_PLUGIN", f"There is no plug-in {slug!r} in this workspace."
    )


def declared_plugin(slug: str) -> PluginError:
    return PluginError(
        409,
        "PLUGIN_DECLARED",
        f"Plug-in {slug!r} is installed by this server's configuration "
        f"({SETTING}), which keeps it in every workspace as it says, secret "
        "included; change it there.",
    )


@dataclass(frozen=True)
class Installed:
    """A plug-in as an install or change left it, and its secret where this
    write made one: shown this once."""

    plugin: Plugin
    secret: str | None


@dataclass(frozen=True)
class RunnableAction:
    """An action of an installed plug-in, as a template run takes it."""

    plugin_slug: str
    name: str
    agents_may_run: bool
    # The template, as the YAML document the template engine runs.
    text: str
    # What a run is listed under.
    template_name: str
    run: PluginRun


def plugin_run(plugin: Plugin, action: str) -> PluginRun:
    return PluginRun(
        slug=plugin.slug,
        action=action,
        room_kinds=frozenset(plugin.room_kinds),
        plugins=frozenset([plugin.slug] if plugin.base_url is not None else []),
    )


class Plugins:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        keyring: Keyring,
        declared: list[DeclaredPlugin],
        urls: InstalledAppUrls,
        apps_url: str | None,
    ) -> None:
        self.session_factory = session_factory
        self._keyring = keyring
        self._apps_url = apps_url
        self._declared: dict[str, tuple[CheckedPlugin, str | None]] = {}
        for declaration in declared:
            try:
                checked = check_manifest(declaration.manifest())
            except PluginError as error:
                raise ValueError(
                    f"{SETTING}: plug-in {declaration.slug!r}: {error.message}"
                ) from error
            if checked.kept and apps_url is None:
                raise ValueError(
                    f"{SETTING}: plug-in {declaration.slug!r} has Switch keep "
                    f"its items, which needs {APPS_SETTING}: the address, on a "
                    "host that is not the dashboard's, people reach them at."
                )
            self._declared[checked.slug] = (checked, declaration.secret)
        self._declared_kinds = {
            kind: checked.slug
            for checked, _secret in self._declared.values()
            for kind in checked.room_kinds
        }
        self._urls = urls
        self._plugins = PluginStore()

    def is_declared(self, slug: str) -> bool:
        return slug in self._declared

    def preview_url_template(self, plugin: Plugin) -> str | None:
        """Where a version of the hosted plug-in's screens is served, live or
        not, with `{version}` for its number; None for a plug-in Switch does
        not host, or with no apps address."""
        if not plugin.hosted or self._apps_url is None:
            return None
        return preview_url(self._apps_url, plugin.tenant_id, plugin.slug, "{version}")

    def version_preview_url(self, tenant_id: str, slug: str, version: int) -> str:
        if self._apps_url is None:
            raise apps_url_unset("A hosted plug-in")
        return preview_url(self._apps_url, tenant_id, slug, version)

    def _values(
        self, checked: CheckedPlugin, tenant_id: str, plugin_id: str
    ) -> dict[str, Any]:
        """The columns of plug-in `plugin_id` in workspace `tenant_id`, the
        secret aside: hosted screens are served at their one address on the
        apps host, and a kept store is where people's browsers reach it there."""
        values = checked.values()
        if not checked.hosted and not checked.kept:
            return values
        if self._apps_url is None:
            raise apps_url_unset(
                f"Plug-in {checked.slug!r} has Switch "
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
            values["base_url"] = kept_url(self._apps_url, plugin_id)
        return values

    def written(self) -> None:
        """A plug-in was installed, changed or removed and committed: the URLs
        this process holds are read again at the next question."""
        self._urls.forget()

    # ── Plug-ins declared in configuration ──────────────────────────────────

    async def declare_in(self, tenant_id: str) -> None:
        """Keep every declared plug-in in the workspace, created where it is
        missing and brought up to its declaration where it differs. One an
        admin installed under a declared slug becomes the declared one, with
        the declared secret."""
        if not self._declared:
            return
        async with tenant_session(self.session_factory, tenant_id) as session:
            await self._plugins.lock(session)
            for checked, secret in self._declared.values():
                await self._require_kinds_free(session, checked)
                existing = await self._plugins.get_by_slug(session, checked.slug)
                plugin_id = existing.id if existing is not None else uuid.uuid4().hex
                values = self._values(checked, tenant_id, plugin_id)
                if existing is not None and self._as_declared(existing, values, secret):
                    continue
                if existing is not None and existing.created_by is not None:
                    logger.warning(
                        "Plug-in %r in workspace %s was installed by an admin; it "
                        "is declared in %s, so it now takes the declared manifest "
                        "and secret",
                        checked.slug,
                        tenant_id,
                        SETTING,
                    )
                await self._plugins.put(
                    session,
                    new_id=plugin_id,
                    slug=checked.slug,
                    values={
                        **values,
                        "live_version": None,
                        "encrypted_secret": (
                            self._keyring.encrypt(secret)
                            if secret is not None
                            else None
                        ),
                    },
                    created_by=None,
                )
            await session.commit()
        self.written()

    def _as_declared(
        self, existing: Plugin, values: dict[str, Any], secret: str | None
    ) -> bool:
        """Whether `existing` already is the declaration (`values`, its
        columns), secret included, so a start rewrites nothing."""
        if any(getattr(existing, key) != value for key, value in values.items()):
            return False
        if existing.encrypted_secret is None or secret is None:
            return existing.encrypted_secret is None and secret is None
        return self._keyring.decrypt(existing.encrypted_secret) == secret

    async def declare_everywhere(self) -> None:
        """`declare_in` for every workspace there is."""
        if not self._declared:
            return
        tenant_ids = await all_tenant_ids(self.session_factory)
        for tenant_id in tenant_ids:
            await self.declare_in(tenant_id)
        logger.info(
            "Declared plug-ins %s kept in %d workspace(s)",
            ", ".join(sorted(self._declared)),
            len(tenant_ids),
        )

    # ── Installing ──────────────────────────────────────────────────────────

    async def list_plugins(self, session: AsyncSession) -> list[Plugin]:
        return await self._plugins.list_all(session)

    async def find(self, session: AsyncSession, slug: str) -> Plugin | None:
        return await self._plugins.get_by_slug(session, slug)

    async def get(self, session: AsyncSession, slug: str) -> Plugin:
        plugin = await self._plugins.get_by_slug(session, slug)
        if plugin is None:
            raise no_such_plugin(slug)
        return plugin

    async def install(
        self, session: AsyncSession, manifest: PluginManifest, *, created_by: str
    ) -> Installed:
        if self.is_declared(manifest.slug):
            raise declared_plugin(manifest.slug)
        checked = check_manifest(manifest)
        await self._plugins.lock(session)
        if await self._plugins.get_by_slug(session, checked.slug) is not None:
            raise PluginError(
                409,
                "PLUGIN_EXISTS",
                f"There is already a plug-in {checked.slug!r} in this workspace; "
                "change it with PUT, or remove it first.",
            )
        await self._require_kinds_free(session, checked)
        secret = new_secret() if checked.has_store else None
        plugin_id = uuid.uuid4().hex
        plugin = await self._plugins.put(
            session,
            new_id=plugin_id,
            slug=checked.slug,
            values={
                **self._values(checked, require_tenant_id(), plugin_id),
                "encrypted_secret": self._sealed(secret),
            },
            created_by=created_by,
        )
        return Installed(plugin=plugin, secret=None if checked.kept else secret)

    async def replace(
        self,
        session: AsyncSession,
        slug: str,
        manifest: PluginManifest,
        *,
        changed_by: str,
    ) -> Installed:
        """Change the plug-in to `manifest`. Its id stays, and so do its secret
        and the items it keeps; a plug-in given items it did not have gets a
        secret, and one whose items are taken away loses its secret. Hosted
        screens keep serving the version that is live; screens no longer
        hosted have none."""
        if self.is_declared(slug):
            raise declared_plugin(slug)
        checked = check_manifest(manifest)
        if checked.slug != slug:
            raise PluginError(
                422,
                "SLUG_CHANGED",
                f"The manifest is plug-in {checked.slug!r}, not {slug!r}; a "
                "plug-in's slug does not change.",
            )
        await self._plugins.lock(session)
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
        plugin = await self._plugins.put(
            session,
            new_id=current.id,
            slug=slug,
            values=values,
            created_by=changed_by,
        )
        return Installed(plugin=plugin, secret=None if checked.kept else secret)

    async def rotate_secret(self, session: AsyncSession, slug: str) -> Installed:
        if self.is_declared(slug):
            raise declared_plugin(slug)
        current = await self.get(session, slug)
        if current.base_url is None:
            raise PluginError(
                409,
                "NO_STORE",
                f"Plug-in {slug!r} keeps no items, so it shares no secret.",
            )
        secret = new_secret()
        plugin = await self._plugins.set_secret(
            session, slug, self._keyring.encrypt(secret)
        )
        if plugin is None:
            raise no_such_plugin(slug)
        return Installed(plugin=plugin, secret=secret)

    async def remove(self, session: AsyncSession, slug: str) -> None:
        """Remove the plug-in, and with it every item it keeps in a room, the
        files Switch keeps for it and the versions of its package."""
        if self.is_declared(slug):
            raise declared_plugin(slug)
        await self._plugins.lock(session)
        if not await self._plugins.delete(session, slug):
            raise no_such_plugin(slug)

    def _sealed(self, secret: str | None) -> str | None:
        return self._keyring.encrypt(secret) if secret is not None else None

    async def _require_kinds_free(
        self, session: AsyncSession, checked: CheckedPlugin
    ) -> None:
        for kind in checked.room_kinds:
            declared_by = self._declared_kinds.get(kind)
            if declared_by is not None and declared_by != checked.slug:
                raise self._kind_taken(checked.slug, kind, declared_by)
            owner = await self._plugins.owner_of_kind(session, kind)
            if owner is not None and owner.slug != checked.slug:
                raise self._kind_taken(checked.slug, kind, owner.slug)

    @staticmethod
    def _kind_taken(slug: str, kind: str, owner: str) -> PluginError:
        return PluginError(
            409,
            "ROOM_KIND_TAKEN",
            f"Plug-in {slug!r} names room kind {kind!r}, which plug-in {owner!r} "
            "owns in this workspace; a kind belongs to one plug-in.",
        )

    # ── Room kinds and actions ──────────────────────────────────────────────

    async def owner_of_kind(self, session: AsyncSession, kind: str) -> Plugin | None:
        return await self._plugins.owner_of_kind(session, kind)

    async def runnable(
        self, session: AsyncSession, slug: str, action_name: str
    ) -> RunnableAction:
        plugin = await self.get(session, slug)
        action = action_of(plugin, action_name)
        missing = setup_missing(plugin.setup, plugin.settings)
        if missing:
            raise PluginError(
                409,
                "NEEDS_SETUP",
                f"{plugin.name} needs setup before it can start new rooms: "
                f"{', '.join(missing)}. A workspace admin fills it in under "
                "Apps, in the app's Settings.",
            )
        return RunnableAction(
            plugin_slug=plugin.slug,
            name=action["name"],
            agents_may_run=bool(action["agentsMayRun"]),
            text=template_text(action["template"]),
            template_name=f"{plugin.name}: {action['title']}",
            run=plugin_run(plugin, action["name"]),
        )


def action_of(plugin: Plugin, name: str) -> dict[str, Any]:
    for action in plugin.actions:
        if action["name"] == name:
            return action
    raise PluginError(
        404,
        "NO_SUCH_ACTION",
        f"Plug-in {plugin.slug!r} has no action {name!r}; it has "
        f"{', '.join(a['name'] for a in plugin.actions) or 'none'}.",
    )


def kind_refusal(kind: str, owner: Plugin | None) -> PluginError:
    """Why a room of `kind` cannot be made other than by its plug-in's action."""
    if owner is None:
        return PluginError(
            422,
            "NO_SUCH_ROOM_KIND",
            f"No plug-in installed here owns room kind {kind!r}, so no room is of it.",
        )
    actions = ", ".join(a["name"] for a in owner.actions) or "none yet"
    return PluginError(
        409,
        "ROOM_KIND_OF_PLUGIN",
        f"A room of kind {kind!r} is made only by an action of plug-in "
        f"{owner.slug!r} ({actions}): run one with run_plugin_action, or "
        f"POST /gateway/plugins/{owner.slug}/actions/<name>.",
    )


def manifest_json(plugin: Plugin) -> dict[str, Any]:
    """The plug-in as the manifest it was installed from, to change and
    install again."""
    out: dict[str, Any] = {"slug": plugin.slug, "name": plugin.name}
    if plugin.description is not None:
        out["description"] = plugin.description
    if plugin.kept:
        out["items"] = {"store": "switch", "types": list(plugin.item_types)}
    elif plugin.base_url is not None:
        items: dict[str, Any] = {
            "baseUrl": plugin.base_url,
            "types": list(plugin.item_types),
        }
        if plugin.relay_url is not None:
            items["relayUrl"] = plugin.relay_url
        if plugin.open_paths:
            items["openPaths"] = list(plugin.open_paths)
        if plugin.self_checked_paths:
            items["selfCheckedPaths"] = list(plugin.self_checked_paths)
        out["items"] = items
    if plugin.hosted:
        out["screens"] = {"hosted": True}
    elif plugin.urls:
        out["screens"] = {"urls": list(plugin.urls)}
    if plugin.room_kinds or plugin.actions:
        out["rooms"] = {
            "kinds": list(plugin.room_kinds),
            "actions": list(plugin.actions),
        }
    if plugin.agents:
        out["agents"] = list(plugin.agents)
    out["settings"] = dict(plugin.settings)
    if plugin.setup:
        out["setup"] = [
            {
                key: value
                for key, value in slot.items()
                if value not in (None, [], False)
            }
            for slot in plugin.setup
        ]
    if plugin.about:
        out["about"] = dict(plugin.about)
    return out
