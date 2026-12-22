"""A room's items, the plugins that keep them, and the passes to them.

Every change to a room's items (placed, changed by its plugin, removed) is
written with a row of its own in the room's history, `ITEM_EVENT_TYPE`,
from the workspace's system client and in the same transaction as the
change. The row is what wakes the room's chat streams, which send it as an
`item` (or `item.removed`) frame rather than a message; nothing else shows or
delivers it (`messages/recorded_types.py`).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import IntegrityError

from switch_core.db.models import Client, Plugin, Room, RoomItem
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.plugin_store import PluginStore, RoomItemStore
from switch_core.db.tenant_lookup import tenant_of_plugin, tenant_of_room_item
from switch_core.messages.recorded_types import ITEM_EVENT_TYPE
from switch_core.messages.row import message_row, new_event_id
from switch_core.plugins.apps_address import apps_url_unset, kept_url
from switch_core.plugins.manifest import (
    ItemType,
    PluginError,
    require_ref,
    require_summary,
    require_title,
    stored_item_types,
)
from switch_core.plugins.passes import PASS_SECONDS, PassClaims, SubjectKind, sign_pass
from switch_core.room_read_only import SYSTEM_CLIENT_TYPE, RoomReadOnly

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.delivery.router import MessageRouter, Routed
    from switch_core.keys import Keyring

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class KnownPlugin:
    """A plugin with its secret opened, for checking what it sends and
    signing what Switch hands out."""

    id: str
    tenant_id: str
    slug: str
    name: str
    base_url: str
    secret: str
    item_types: list[ItemType]
    # Where the relay reaches the store, and what it lets through with no
    # Switch pass (`relay.py`).
    relay_url: str
    open_paths: tuple[str, ...]
    self_checked_paths: tuple[str, ...]
    # Switch keeps its items itself (`kept_store.py`): `base_url` and
    # `relay_url` are then no addresses, and the relay forwards nothing.
    kept: bool

    def item_type(self, name: str) -> ItemType | None:
        return next((t for t in self.item_types if t.name == name), None)


@dataclass(frozen=True)
class IssuedPass:
    token: str
    url: str
    expires_at: datetime


def no_such_item() -> PluginError:
    return PluginError(404, "NO_SUCH_ITEM", "There is no such item in this room.")


def not_kept_by_plugin() -> PluginError:
    return PluginError(404, "NO_SUCH_ITEM", "This plugin keeps no such item.")


def no_such_plugin() -> PluginError:
    return PluginError(404, "NO_SUCH_PLUGIN", "There is no such plugin.")


def item_type_of(plugin: Plugin, name: str) -> ItemType | None:
    return next(
        (t for t in stored_item_types(plugin.item_types) if t.name == name), None
    )


def agent_item(item: RoomItem, plugin: Plugin) -> dict[str, Any]:
    """An item as an agent is shown it."""
    return {
        "item_id": item.id,
        "plugin": plugin.slug,
        "type": item.type,
        "ref": item.ref,
        "title": item.title,
        "summary": item.summary,
        "revision": item.revision,
        "updated_at": item.updated_at.isoformat(),
    }


def agent_item_types(pairs: list[tuple[RoomItem, Plugin]]) -> list[dict[str, Any]]:
    """For each plugin and type present among `pairs`, what an agent reads
    to work with items of that type."""
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for item, plugin in pairs:
        key = (plugin.slug, item.type)
        if key in seen:
            continue
        seen.add(key)
        item_type = item_type_of(plugin, item.type)
        if item_type is None:
            logger.error(
                "Item %s is of type %r, which plugin %s no longer lists",
                item.id,
                item.type,
                plugin.slug,
            )
            continue
        out.append(
            {
                "plugin": plugin.slug,
                "type": item_type.name,
                "instructions": item_type.instructions,
                "accesses": list(item_type.accesses),
            }
        )
    return out


def store_url_for_people(plugin: Plugin, apps_url: str | None) -> str:
    """Where a person's browser reaches the plug-in's store: its own address,
    or, for one Switch keeps, the kept store on the apps address."""
    if not plugin.kept:
        assert plugin.base_url is not None, "a pass is to an item of a store"
        return plugin.base_url
    if apps_url is None:
        raise apps_url_unset(f"Opening an item of plug-in {plugin.slug!r}")
    return kept_url(apps_url, plugin.id)


def issue_pass(
    keyring: Keyring,
    item: RoomItem,
    plugin: Plugin,
    *,
    access: str,
    subject: str,
    subject_kind: SubjectKind,
    url: Callable[[Plugin], str],
) -> IssuedPass:
    """A pass to `item` for `subject`, who the caller has checked is in the
    item's room. `access` must be one the item's type lists. `url` says where
    the subject reaches the plug-in's store, asked once the pass may be had."""
    item_type = item_type_of(plugin, item.type)
    if item_type is None or plugin.base_url is None or plugin.encrypted_secret is None:
        raise PluginError(
            409,
            "NO_SUCH_ITEM_TYPE",
            f"Plug-in {plugin.slug!r} no longer keeps items of type {item.type!r}.",
        )
    if access not in item_type.accesses:
        raise PluginError(
            422,
            "NO_SUCH_ACCESS",
            f"A {item.type} item takes a pass for "
            f"{', '.join(item_type.accesses)}, not {access!r}.",
        )
    issued_at = int(time.time())
    expires = issued_at + PASS_SECONDS
    token = sign_pass(
        keyring.decrypt(plugin.encrypted_secret),
        PassClaims(
            plugin=plugin.id,
            plugin_slug=plugin.slug,
            tenant=item.tenant_id,
            room=item.room_id,
            item=item.id,
            ref=item.ref,
            type=item.type,
            access=access,
            sub=subject,
            sub_kind=subject_kind,
            iat=issued_at,
            exp=expires,
        ),
    )
    return IssuedPass(
        token=token,
        url=url(plugin),
        expires_at=datetime.fromtimestamp(expires, UTC),
    )


class RoomItems:
    """Placing plug-ins' items in rooms, vouching for the people and agents in
    a room, and taking a plug-in's word that an item changed. Installing
    plug-ins is `service.Plugins`'s."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        router: MessageRouter,
        keyring: Keyring,
        apps_url: str | None,
    ) -> None:
        self.session_factory = session_factory
        self._router = router
        self._keyring = keyring
        self._apps_url = apps_url
        self._plugins = PluginStore()
        self._items = RoomItemStore()
        self._clients = ClientStore()

    def known(self, plugin: Plugin) -> KnownPlugin | None:
        """The plug-in's store with its secret opened; None for a plug-in that
        keeps no items, which sends no notices."""
        if plugin.base_url is None or plugin.encrypted_secret is None:
            return None
        return KnownPlugin(
            id=plugin.id,
            tenant_id=plugin.tenant_id,
            slug=plugin.slug,
            name=plugin.name,
            base_url=plugin.base_url,
            secret=self._keyring.decrypt(plugin.encrypted_secret),
            item_types=stored_item_types(plugin.item_types),
            relay_url=plugin.relay_url or plugin.base_url,
            open_paths=tuple(plugin.open_paths),
            self_checked_paths=tuple(plugin.self_checked_paths),
            kept=plugin.kept,
        )

    # ── A room's items ──────────────────────────────────────────────────────

    async def list_items(
        self, session: AsyncSession, room_id: str
    ) -> list[tuple[RoomItem, Plugin]]:
        return await self._items.list_for_room(session, room_id)

    async def item_in_room(
        self, session: AsyncSession, room_id: str, item_id: str
    ) -> tuple[RoomItem, Plugin]:
        found = await self._items.get(session, item_id)
        if found is None or found[0].room_id != room_id:
            raise no_such_item()
        return found

    async def create_item(
        self,
        tenant_id: str,
        room: Room,
        *,
        plugin_slug: str,
        type_: str,
        ref: str | None,
        title: str,
        summary: dict[str, Any],
        created_by: str | None,
    ) -> tuple[RoomItem, Plugin]:
        """Place a new item of `plugin_slug`'s `type_` in `room`. `ref` is the
        plugin's own id for it; a new one is made where none is given."""
        title = require_title(title)
        summary = require_summary(summary)
        ref = require_ref(ref) if ref is not None else uuid.uuid4().hex
        async with tenant_session(self.session_factory, tenant_id) as session:
            plugin = await self._plugins.get_by_slug(session, plugin_slug)
            if plugin is None:
                raise PluginError(
                    404,
                    "NO_SUCH_PLUGIN",
                    f"There is no plugin {plugin_slug!r} in this workspace.",
                )
            if item_type_of(plugin, type_) is None:
                raise PluginError(
                    422,
                    "NO_SUCH_ITEM_TYPE",
                    f"Plugin {plugin_slug!r} keeps no items of type {type_!r}.",
                )
            exists = PluginError(
                409,
                "ITEM_EXISTS",
                f"Plugin {plugin_slug!r} already has a {type_} {ref!r} in a room.",
            )
            if await self._items.ref_taken(session, plugin.id, type_, ref):
                raise exists
            try:
                item = await self._items.create(
                    session,
                    RoomItem(
                        id=uuid.uuid4().hex,
                        room_id=room.id,
                        plugin_id=plugin.id,
                        type=type_,
                        ref=ref,
                        title=title,
                        summary=summary,
                        revision=0,
                        created_by=created_by,
                    ),
                )
            except IntegrityError as error:
                if "uq_room_items_ref" not in str(error.orig):
                    raise
                raise exists from error
            routed = await self._tell_room(
                session, tenant_id, room, item.id, item.revision, removed=False
            )
            await session.commit()
        routed.committed()
        return item, plugin

    async def delete_item(self, tenant_id: str, room: Room, item_id: str) -> None:
        async with tenant_session(self.session_factory, tenant_id) as session:
            if not await self._items.delete(session, room.id, item_id):
                raise no_such_item()
            routed = await self._tell_room(
                session, tenant_id, room, item_id, None, removed=True
            )
            await session.commit()
        routed.committed()

    # ── Passes ──────────────────────────────────────────────────────────────

    def issue_pass(
        self,
        item: RoomItem,
        plugin: Plugin,
        *,
        access: str,
        subject: str,
        subject_kind: SubjectKind,
    ) -> IssuedPass:
        return issue_pass(
            self._keyring,
            item,
            plugin,
            access=access,
            subject=subject,
            subject_kind=subject_kind,
            url=lambda plugin: store_url_for_people(plugin, self._apps_url),
        )

    # ── Change notices ──────────────────────────────────────────────────────

    async def plugin_by_id(self, plugin_id: str) -> KnownPlugin | None:
        """The plugin a change notice names by id, found in whichever
        workspace holds it; None where no workspace does."""
        tenant_id = await tenant_of_plugin(self.session_factory, plugin_id)
        if tenant_id is None:
            return None
        async with tenant_session(self.session_factory, tenant_id) as session:
            plugin = await self._plugins.get(session, plugin_id)
        return None if plugin is None else self.known(plugin)

    async def plugin_by_slug_for_item(self, slug: str, item_id: str) -> KnownPlugin:
        """The plugin a change notice names by slug, in the workspace of the
        item it is about. A slug names a plugin in every workspace that has
        one by that name, so the item says which workspace."""
        tenant_id = await tenant_of_room_item(self.session_factory, item_id)
        if tenant_id is None:
            raise not_kept_by_plugin()
        async with tenant_session(self.session_factory, tenant_id) as session:
            plugin = await self._plugins.get_by_slug(session, slug)
            if plugin is None:
                raise no_such_plugin()
            found = await self._items.get(session, item_id)
        known = self.known(plugin)
        if found is None or found[1].id != plugin.id or known is None:
            raise not_kept_by_plugin()
        return known

    async def apply_change(
        self,
        plugin: KnownPlugin,
        *,
        item_id: str,
        revision: int,
        summary: dict[str, Any] | None,
        title: str | None,
    ) -> bool:
        """Store what the plugin says of its item, when `revision` is newer
        than the one held, and tell the item's room. False, changing nothing,
        when it is not."""
        if summary is not None:
            require_summary(summary)
        if title is not None:
            title = require_title(title)
        async with tenant_session(self.session_factory, plugin.tenant_id) as session:
            routed = await self.change_in(
                session,
                plugin,
                item_id=item_id,
                revision=revision,
                summary=summary,
                title=title,
            )
            if routed is None:
                return False
            await session.commit()
        routed.committed()
        return True

    async def change_in(
        self,
        session: AsyncSession,
        plugin: KnownPlugin,
        *,
        item_id: str,
        revision: int,
        summary: dict[str, Any] | None,
        title: str | None,
    ) -> Routed | None:
        """`apply_change` within the caller's transaction, in the plug-in's
        workspace: the caller commits, then calls `committed()` on what this
        answers. None, changing nothing, when `revision` is not newer."""
        item = await self._items.apply_change(
            session,
            plugin_id=plugin.id,
            item_id=item_id,
            revision=revision,
            summary=summary,
            title=title,
        )
        if item is None:
            found = await self._items.get(session, item_id)
            if found is None or found[1].id != plugin.id:
                raise not_kept_by_plugin()
            return None
        room = await session.get(Room, item.room_id)
        assert room is not None, "room_items.room_id is a foreign key"
        return await self._tell_room(
            session, plugin.tenant_id, room, item.id, item.revision, removed=False
        )

    # ── Telling the room ────────────────────────────────────────────────────

    async def _system_client(self, session: AsyncSession, tenant_id: str) -> Client:
        for client in await self._clients.get_by_type(session, SYSTEM_CLIENT_TYPE):
            if client.tenant_id == tenant_id:
                return client
        raise RuntimeError(
            f"Workspace {tenant_id} has no system client to write its rooms' "
            "item changes; it is created at boot (`ensure_system_client`)."
        )

    async def _tell_room(
        self,
        session: AsyncSession,
        tenant_id: str,
        room: Room,
        item_id: str,
        revision: int | None,
        *,
        removed: bool,
    ) -> Routed:
        system = await self._system_client(session, tenant_id)
        content: dict[str, object] = {"item_id": item_id, "removed": removed}
        if revision is not None:
            content["revision"] = revision
        try:
            return await self._router.store(
                session,
                tenant_id=tenant_id,
                room_id=room.id,
                transport_room_id=room.transport_room_id,
                message=message_row(
                    room_id=room.id,
                    event_id=new_event_id(),
                    sender_id=system.transport_user_id,
                    sender_client_id=system.id,
                    sender_name=system.display_name,
                    event_type=ITEM_EVENT_TYPE,
                    content=content,
                    client_txn_id=None,
                ),
                attachments=[],
            )
        except RoomReadOnly as error:
            raise PluginError(409, "ROOM_READ_ONLY", str(error)) from error
