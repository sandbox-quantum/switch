"""Plug-ins declared in configuration (`SWITCH_PLUGINS`), against Postgres.

The declaration is checked as the configuration is read. At start every
workspace gets each declared plug-in, under one slug and one secret, and so
does a workspace created later; the gateway lists it as declared and will not
change it, remove it or give it a new secret. Its change notices may name it by slug, and
the item they are about says which workspace's plugin that is.

The keeping and the notices run as the restricted role (`rls_harness`), the
one the policies apply to, so the cross-workspace lookups are proved to work
where production runs them.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.config import SwitchConfig
from switch_core.db.engine import create_session_factory
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    Message,
    Plugin,
    Room,
    RoomItem,
    Tenant,
    User,
)
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.tenant_store import TenantStore
from switch_core.gateway.plugins import plugin_error_response
from switch_core.gateway.plugins import router as plugins_router
from switch_core.messages.notify import MessageListener
from switch_core.messages.recorded_types import ITEM_EVENT_TYPE
from switch_core.plugins.declared import DeclaredPlugin
from switch_core.plugins.items import RoomItems
from switch_core.plugins.manifest import PluginError
from switch_core.plugins.notices import (
    CHANGED_PATH,
    create_plugin_notice_router,
    notice_signature,
)
from switch_core.plugins.packages import PluginPackages
from switch_core.plugins.passes import verify_pass
from switch_core.plugins.service import Plugins
from switch_core.plugins.urls import installed_app_urls
from switch_core.tenant_context import tenant_scope
from tests.conftest import TEST_KEYRING, RLSHarness
from tests.ownership import NeverOwned
from tests.routing import router_on
from tests.switch_core.management.harness import (
    Harness,
    add_admin,
    add_member,
    build_harness,
    cookies_for,
)

SECRET_ENV = "SWITCH_PLUGIN_SECRET_TEST_STORE"
SECRET = "a-declared-secret-shared-by-every-workspace"
ITEM_TYPES = [
    {
        "name": "design",
        "instructions": "Open the design at {url}/designs/{ref} with the pass.",
        "accesses": ["read", "write"],
    }
]
DELIVERY_TIMEOUT = 10.0

_BASE_CONFIG: dict[str, Any] = dict(
    db_host="db",
    db_port="5432",
    db_user="postgres",
    db_password="pw",
    db_name="switch",
    id_server_name="switch.local",
    agent_registration_token="token",
    secret_keys="test:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    gateway_admin_email="admin@example.com",
    gateway_admin_password="pw",
    feature_flags_enabled="plugins",
)


def _store(**overrides: Any) -> dict[str, Any]:
    """The declaration's `items`: its store and the types it keeps."""
    return {"baseUrl": "https://store.example.com", "types": ITEM_TYPES, **overrides}


def _declaration(**overrides: Any) -> dict[str, Any]:
    return {
        "slug": "store",
        "name": "Store",
        "items": _store(),
        "secretEnv": SECRET_ENV,
        **overrides,
    }


def _declared(
    monkeypatch: pytest.MonkeyPatch, secret: str = SECRET, **overrides: Any
) -> DeclaredPlugin:
    monkeypatch.setenv(SECRET_ENV, secret)
    return DeclaredPlugin.model_validate(_declaration(**overrides))


def _service(
    factory: async_sessionmaker[AsyncSession], declared: list[DeclaredPlugin]
) -> Plugins:
    return Plugins(
        session_factory=factory,
        keyring=TEST_KEYRING,
        declared=declared,
        urls=installed_app_urls(factory, enabled=True, apps_url=None),
        apps_url=None,
    )


def _items(factory: async_sessionmaker[AsyncSession]) -> RoomItems:
    return RoomItems(
        session_factory=factory,
        router=router_on(factory),
        keyring=TEST_KEYRING,
        apps_url=None,
    )


def _manifest(**overrides: Any) -> dict[str, Any]:
    """The declaration as an install's body, which has no secret."""
    return {k: v for k, v in _declaration(**overrides).items() if k != "secretEnv"}


def _code(response: httpx.Response) -> str:
    return str(response.json()["detail"]["code"])


# ── The declaration ──────────────────────────────────────────────────────────


def test_a_declaration_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    monkeypatch.setenv("SWITCH_PLUGINS", json.dumps([_declaration()]))

    [declared] = SwitchConfig(**_BASE_CONFIG).switch_plugins

    assert (declared.slug, declared.name) == ("store", "Store")
    assert declared.items is not None
    assert (declared.items.base_url, declared.items.types) == (
        "https://store.example.com",
        ITEM_TYPES,
    )
    assert declared.secret == SECRET
    assert SECRET not in repr(declared)
    assert SECRET not in json.dumps(declared.model_dump())


def test_no_declaration_declares_nothing() -> None:
    assert SwitchConfig(**_BASE_CONFIG).switch_plugins == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"slug": "Not A Slug"}, "is not a slug"),
        ({"items": _store(baseUrl="ftp://store.example.com")}, "is not a base URL"),
        ({"name": " "}, "name is 1 to"),
        (
            {
                "items": _store(
                    types=[{"name": "design", "instructions": "", "accesses": []}]
                )
            },
            "does not list read, write",
        ),
        ({"items": _store(types=[])}, "at least one type"),
        ({"secretEnv": ""}, "names no `secretEnv`"),
        ({"items": None}, "leave out `secretEnv`"),
        ({"secret": "inline"}, "Extra inputs are not permitted"),
        ({"baseUrl": "https://store.example.com"}, "Extra inputs are not permitted"),
    ],
)
def test_a_bad_declaration_stops_the_server(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], message: str
) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    with pytest.raises(ValidationError, match=message):
        SwitchConfig(**_BASE_CONFIG, switch_plugins=[_declaration(**change)])


def test_declaring_with_plugins_off_stops_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    with pytest.raises(ValidationError, match="add plugins to FEATURE_FLAGS_ENABLED"):
        SwitchConfig(
            **{**_BASE_CONFIG, "feature_flags_enabled": ""},
            switch_plugins=[_declaration()],
        )


@pytest.mark.parametrize("value", [None, "", "   "])
def test_a_declaration_whose_secret_is_not_set_stops_the_server(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(SECRET_ENV, raising=False)
    else:
        monkeypatch.setenv(SECRET_ENV, value)
    with pytest.raises(ValidationError, match=f"{SECRET_ENV}, which is not set"):
        SwitchConfig(**_BASE_CONFIG, switch_plugins=[_declaration()])


def test_a_slug_declared_twice_stops_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    with pytest.raises(ValidationError, match="declares plug-in 'store' twice"):
        SwitchConfig(
            **_BASE_CONFIG,
            switch_plugins=[_declaration(), _declaration(name="Another store")],
        )


def test_a_room_kind_declared_by_two_plugins_stops_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    rooms = {"kinds": ["design"], "actions": []}
    with pytest.raises(ValidationError, match="belongs to both plug-in 'store'"):
        SwitchConfig(
            **_BASE_CONFIG,
            switch_plugins=[
                _declaration(rooms=rooms),
                _declaration(slug="other", rooms=rooms),
            ],
        )


# ── Every workspace has it ───────────────────────────────────────────────────


async def _tenant(harness: RLSHarness) -> str:
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    async with harness.owner() as session:
        session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        await session.commit()
    return tenant_id


async def _plugins(harness: RLSHarness) -> dict[str, Plugin]:
    """Each workspace's plug-in `store`, by workspace."""
    async with harness.owner() as session:
        rows = await session.scalars(select(Plugin).where(Plugin.slug == "store"))
        return {plugin.tenant_id: plugin for plugin in rows}


async def test_start_keeps_the_declared_plugin_in_every_workspace(
    rls_harness: RLSHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = await _tenant(rls_harness)
    service = _service(rls_harness.restricted, [_declared(monkeypatch)])

    await service.declare_everywhere()

    plugins = await _plugins(rls_harness)
    assert sorted(plugins) == sorted([TENANT_ZERO_ID, other])
    for plugin in plugins.values():
        assert (plugin.name, plugin.base_url, plugin.item_types) == (
            "Store",
            "https://store.example.com",
            ITEM_TYPES,
        )
        assert plugin.created_by is None
        assert plugin.encrypted_secret is not None
        assert SECRET not in plugin.encrypted_secret
        assert TEST_KEYRING.decrypt(plugin.encrypted_secret) == SECRET
    assert plugins[TENANT_ZERO_ID].id != plugins[other].id


async def test_starting_again_changes_nothing(
    rls_harness: RLSHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _tenant(rls_harness)
    service = _service(rls_harness.restricted, [_declared(monkeypatch)])
    await service.declare_everywhere()
    first = {
        tenant_id: (p.id, p.encrypted_secret, p.updated_at)
        for tenant_id, p in (await _plugins(rls_harness)).items()
    }

    await service.declare_everywhere()
    await _service(
        rls_harness.restricted, [_declared(monkeypatch)]
    ).declare_everywhere()

    again = {
        tenant_id: (p.id, p.encrypted_secret, p.updated_at)
        for tenant_id, p in (await _plugins(rls_harness)).items()
    }
    assert again == first


async def test_a_changed_declaration_updates_every_workspace_in_place(
    rls_harness: RLSHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = await _tenant(rls_harness)
    await _service(
        rls_harness.restricted, [_declared(monkeypatch)]
    ).declare_everywhere()
    ids = {t: p.id for t, p in (await _plugins(rls_harness)).items()}

    changed = _declared(
        monkeypatch,
        secret="a-new-secret-from-the-next-release",
        name="Design store",
        items=_store(baseUrl="https://designs.example.com"),
    )
    await _service(rls_harness.restricted, [changed]).declare_everywhere()

    plugins = await _plugins(rls_harness)
    assert {t: p.id for t, p in plugins.items()} == ids
    for tenant_id in (TENANT_ZERO_ID, other):
        plugin = plugins[tenant_id]
        assert (plugin.name, plugin.base_url) == (
            "Design store",
            "https://designs.example.com",
        )
        assert plugin.encrypted_secret is not None
        assert (
            TEST_KEYRING.decrypt(plugin.encrypted_secret)
            == "a-new-secret-from-the-next-release"
        )


async def test_starting_at_once_in_two_processes_keeps_one_plugin_each(
    rls_harness: RLSHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _tenant(rls_harness)
    declared = _declared(monkeypatch)

    await asyncio.gather(
        *(
            _service(rls_harness.restricted, [declared]).declare_everywhere()
            for _ in range(4)
        )
    )

    async with rls_harness.owner() as session:
        count = await session.scalar(select(func.count()).select_from(Plugin))
    assert count == 2


async def test_a_plugin_an_admin_installed_becomes_the_declared_one(
    rls_harness: RLSHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with rls_harness.owner() as session:
        admin = User(name="ada", email="ada@example.invalid", role="user")
        session.add(admin)
        await session.commit()
        admin_id = admin.id
    with tenant_scope(TENANT_ZERO_ID):
        async with rls_harness.owner() as session:
            installed = Plugin(
                slug="store",
                name="Installed",
                base_url="http://127.0.0.1:8100",
                encrypted_secret=TEST_KEYRING.encrypt("the-admin-was-shown-this"),
                item_types=ITEM_TYPES,
                created_by=admin_id,
            )
            session.add(installed)
            await session.commit()
            installed_id = installed.id

    await _service(
        rls_harness.restricted, [_declared(monkeypatch)]
    ).declare_everywhere()

    plugin = (await _plugins(rls_harness))[TENANT_ZERO_ID]
    assert plugin.id == installed_id
    assert (plugin.name, plugin.base_url) == ("Store", "https://store.example.com")
    assert plugin.encrypted_secret is not None
    assert TEST_KEYRING.decrypt(plugin.encrypted_secret) == SECRET


async def test_a_workspace_created_later_has_it_from_the_start(
    rls_harness: RLSHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(rls_harness.restricted, [_declared(monkeypatch)])
    lifecycle = ClientLifecycleService(
        provisioning=MagicMock(),
        client_store=ClientStore(),
        tenant_store=TenantStore(),
        client_factory=MagicMock(),
        session_factory=rls_harness.restricted,
        config=SimpleNamespace(id_server_name="test"),  # type: ignore[arg-type]
        tenants_isolated=True,
        ownership=NeverOwned(),  # type: ignore[arg-type]
        cursor_writer=MagicMock(),
    )
    lifecycle.add_tenant_provisioner(service.declare_in)
    await lifecycle.ensure_system_client("admin")

    tenant = await lifecycle.create_tenant(
        name="Acme", slug="acme", organization_id=TENANT_ZERO_ID
    )

    plugins = await _plugins(rls_harness)
    assert tenant.id in plugins
    assert plugins[tenant.id].encrypted_secret is not None
    assert TEST_KEYRING.decrypt(plugins[tenant.id].encrypted_secret) == SECRET


# ── The gateway ──────────────────────────────────────────────────────────────


@pytest.fixture
def gateway(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[Harness, Plugins]]:
    harness = build_harness(session_factory)
    service = _service(session_factory, [_declared(monkeypatch)])
    harness.gateway_app.state.plugins = service
    harness.gateway_app.state.plugin_packages = PluginPackages(
        plugins=service,
        keyring=TEST_KEYRING,
        apps_url=None,
        max_bytes=1024 * 1024,
    )
    harness.gateway_app.add_exception_handler(PluginError, plugin_error_response)
    harness.gateway_app.include_router(plugins_router, prefix="/plugins")
    yield harness, service


async def test_the_gateway_lists_it_as_declared_and_will_not_change_it(
    gateway: tuple[Harness, Plugins],
) -> None:
    harness, service = gateway
    await service.declare_in(TENANT_ZERO_ID)
    admin = await add_admin(harness.session_factory, "ada")
    member = await add_member(harness.session_factory, "bo")

    async with harness.client() as client:
        listed = await client.get("/gateway/plugins", cookies=cookies_for(member))
        assert listed.status_code == 200
        [plugin] = listed.json()["plugins"]
        assert (plugin["slug"], plugin["declared"]) == ("store", True)
        assert SECRET not in listed.text

        for method, path, body in (
            ("POST", "/gateway/plugins/store/secret", None),
            ("DELETE", "/gateway/plugins/store", None),
            ("POST", "/gateway/plugins", _manifest()),
            ("PUT", "/gateway/plugins/store", _manifest(name="Changed")),
        ):
            response = await client.request(
                method, path, json=body, cookies=cookies_for(admin)
            )
            assert (response.status_code, _code(response)) == (
                409,
                "PLUGIN_DECLARED",
            ), path

        installed = await client.post(
            "/gateway/plugins",
            json=_manifest(slug="other"),
            cookies=cookies_for(admin),
        )
        assert installed.status_code == 201, installed.text
        assert installed.json()["plugin"]["declared"] is False

    async with harness.session_factory() as session:
        stored = await session.scalar(select(Plugin).where(Plugin.slug == "store"))
    assert stored is not None
    assert stored.name == "Store"
    assert stored.encrypted_secret is not None
    assert TEST_KEYRING.decrypt(stored.encrypted_secret) == SECRET


# ── Notices by slug ──────────────────────────────────────────────────────────


async def _room_with_item(
    owner: async_sessionmaker[AsyncSession], tenant_id: str, plugin_id: str
) -> tuple[str, str]:
    """A room of `tenant_id` with an item of the plugin's in it, and the
    workspace's system client to write its changes."""
    with tenant_scope(tenant_id):
        async with owner() as session:
            session.add(
                Client(
                    type="admin",
                    transport_user_id=f"@switch-admin-{tenant_id}:test",
                    display_name="admin",
                )
            )
            room = Room(
                transport_room_id=f"!items-{uuid.uuid4().hex[:8]}:test",
                name="items",
                description="",
            )
            session.add(room)
            await session.flush()
            item = RoomItem(
                room_id=room.id,
                plugin_id=plugin_id,
                type="design",
                ref=f"design-{uuid.uuid4().hex[:8]}",
                title="Home",
                summary={},
                revision=0,
                created_by=None,
            )
            session.add(item)
            await session.commit()
            return room.id, item.id


async def _send(
    client: httpx.AsyncClient,
    named: str,
    body: dict[str, Any],
    secret: str = SECRET,
) -> httpx.Response:
    raw = json.dumps(body).encode()
    timestamp = str(int(time.time()))
    return await client.post(
        CHANGED_PATH,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Switch-Plugin": named,
            "X-Switch-Timestamp": timestamp,
            "X-Switch-Signature": notice_signature(secret, timestamp, raw),
        },
    )


def _notice_client(items: RoomItems) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(create_plugin_notice_router(items))
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def _item(owner: async_sessionmaker[AsyncSession], item_id: str) -> RoomItem:
    async with owner() as session:
        item = await session.scalar(select(RoomItem).where(RoomItem.id == item_id))
        assert item is not None
        return item


@pytest.fixture
async def two_workspaces(
    rls_harness: RLSHarness, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[RoomItems, dict[str, str]]]:
    """The declared plug-in in two workspaces, with an item of it in a room
    of each: workspace → item id."""
    other = await _tenant(rls_harness)
    await _service(
        rls_harness.restricted, [_declared(monkeypatch)]
    ).declare_everywhere()
    items = _items(rls_harness.restricted)
    plugins = await _plugins(rls_harness)
    item_ids = {}
    for tenant_id in (TENANT_ZERO_ID, other):
        _, item_ids[tenant_id] = await _room_with_item(
            rls_harness.owner, tenant_id, plugins[tenant_id].id
        )
    yield items, item_ids


async def test_a_notice_by_slug_changes_the_item_in_its_own_workspace(
    rls_harness: RLSHarness, two_workspaces: tuple[RoomItems, dict[str, str]]
) -> None:
    items, item_ids = two_workspaces
    other = next(t for t in item_ids if t != TENANT_ZERO_ID)

    async with _notice_client(items) as client:
        for tenant_id, item_id in item_ids.items():
            applied = await _send(
                client, "store", {"item": item_id, "revision": 2, "title": tenant_id}
            )
            assert applied.status_code == 200, applied.text
            assert applied.json() == {"applied": True}
        stale = await _send(client, "store", {"item": item_ids[other], "revision": 1})
        assert stale.json() == {"applied": False}

    for tenant_id, item_id in item_ids.items():
        item = await _item(rls_harness.owner, item_id)
        assert (item.tenant_id, item.revision, item.title) == (tenant_id, 2, tenant_id)
    async with rls_harness.owner() as session:
        rows = await session.scalars(
            select(Message.tenant_id).where(Message.event_type == ITEM_EVENT_TYPE)
        )
        assert sorted(rows) == sorted(item_ids)


async def test_a_notice_by_slug_is_refused_as_a_notice_by_id_is(
    rls_harness: RLSHarness,
    two_workspaces: tuple[RoomItems, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items, item_ids = two_workspaces
    item_id = item_ids[TENANT_ZERO_ID]
    with tenant_scope(TENANT_ZERO_ID):
        async with rls_harness.owner() as session:
            another = Plugin(
                slug="another",
                name="Another",
                base_url="https://another.example.com",
                encrypted_secret=TEST_KEYRING.encrypt("another-secret"),
                item_types=ITEM_TYPES,
                created_by=None,
            )
            session.add(another)
            await session.commit()

    async with _notice_client(items) as client:
        wrong_secret = await _send(
            client, "store", {"item": item_id, "revision": 1}, secret="not-it"
        )
        assert (wrong_secret.status_code, _code(wrong_secret)) == (
            401,
            "BAD_SIGNATURE",
        )
        unknown_slug = await _send(client, "nobody", {"item": item_id, "revision": 1})
        assert (unknown_slug.status_code, _code(unknown_slug)) == (
            404,
            "NO_SUCH_PLUGIN",
        )
        not_its_item = await _send(
            client,
            "another",
            {"item": item_id, "revision": 1},
            secret="another-secret",
        )
        assert (not_its_item.status_code, _code(not_its_item)) == (
            404,
            "NO_SUCH_ITEM",
        )
        no_item = await _send(client, "store", {"item": "no-such-item", "revision": 1})
        assert (no_item.status_code, _code(no_item)) == (404, "NO_SUCH_ITEM")
        not_a_slug = await _send(client, "Not A Slug", {"item": item_id, "revision": 1})
        assert (not_a_slug.status_code, _code(not_a_slug)) == (404, "NO_SUCH_PLUGIN")
        no_body = await _send(client, "store", {"revision": 1})
        assert (no_body.status_code, _code(no_body)) == (422, "INVALID_NOTICE")

    for item_id in item_ids.values():
        assert (await _item(rls_harness.owner, item_id)).revision == 0


async def test_a_notice_by_id_still_names_the_one_plugin(
    rls_harness: RLSHarness, two_workspaces: tuple[RoomItems, dict[str, str]]
) -> None:
    items, item_ids = two_workspaces
    plugins = await _plugins(rls_harness)
    other = next(t for t in item_ids if t != TENANT_ZERO_ID)

    async with _notice_client(items) as client:
        applied = await _send(
            client,
            plugins[TENANT_ZERO_ID].id,
            {"item": item_ids[TENANT_ZERO_ID], "revision": 1},
        )
        assert applied.json() == {"applied": True}
        elsewhere = await _send(
            client, plugins[TENANT_ZERO_ID].id, {"item": item_ids[other], "revision": 1}
        )
        assert (elsewhere.status_code, _code(elsewhere)) == (404, "NO_SUCH_ITEM")


async def test_a_pass_names_the_plugin_by_id_and_by_slug(
    rls_harness: RLSHarness, two_workspaces: tuple[RoomItems, dict[str, str]]
) -> None:
    items, item_ids = two_workspaces
    plugins = await _plugins(rls_harness)
    for tenant_id, item_id in item_ids.items():
        item = await _item(rls_harness.owner, item_id)
        issued = items.issue_pass(
            item,
            plugins[tenant_id],
            access="read",
            subject="user-1",
            subject_kind="user",
        )
        claims = verify_pass(SECRET, issued.token, int(time.time()))
        assert (claims.plugin, claims.plugin_slug, claims.tenant) == (
            plugins[tenant_id].id,
            "store",
            tenant_id,
        )


# ── Two replicas ─────────────────────────────────────────────────────────────


class _Woken:
    def __init__(self) -> None:
        self.rooms: list[str] = []
        self._anything = asyncio.Event()

    async def __call__(self, room_id: str) -> None:
        self.rooms.append(room_id)
        self._anything.set()

    async def wait(self) -> None:
        await asyncio.wait_for(self._anything.wait(), DELIVERY_TIMEOUT)
        self._anything.clear()


@pytest.fixture
async def replica_listeners(
    postgres_schema: str,
) -> AsyncIterator[tuple[MessageListener, MessageListener]]:
    listeners = tuple(
        MessageListener(
            lambda: create_async_engine(postgres_schema, poolclass=NullPool)
        )
        for _ in range(2)
    )
    for listener in listeners:
        await listener.start()
    try:
        for listener in listeners:
            await asyncio.wait_for(listener.connected.wait(), DELIVERY_TIMEOUT)
        yield listeners[0], listeners[1]
    finally:
        for listener in listeners:
            await listener.stop()


async def test_an_applied_notice_wakes_the_rooms_streams_on_another_replica(
    session_factory: async_sessionmaker[AsyncSession],
    postgres_schema: str,
    replica_listeners: tuple[MessageListener, MessageListener],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slots run two switch-core processes behind one Service: the store's
    notice reaches one, a person's chat stream is served by the other. The
    change is written as the room's `com.switch.item` row, and the other
    process's listener, on its own connection, wakes the stream for it."""
    _, listener_b = replica_listeners
    engine_a = create_async_engine(postgres_schema)
    try:
        factory_a = create_session_factory(engine_a)
        await _service(factory_a, [_declared(monkeypatch)]).declare_in(TENANT_ZERO_ID)
        replica_a = _items(factory_a)
        async with session_factory() as session:
            plugin_id = await session.scalar(
                select(Plugin.id).where(Plugin.slug == "store")
            )
        assert plugin_id is not None
        room_id, item_id = await _room_with_item(
            session_factory, TENANT_ZERO_ID, plugin_id
        )
        async with session_factory() as session:
            head = await session.scalar(
                select(func.coalesce(func.max(Message.seq), 0)).where(
                    Message.room_id == room_id
                )
            )

        stream = _Woken()
        listener_b.subscribe(room_id, stream)
        await stream.wait()
        stream.rooms.clear()

        async with _notice_client(replica_a) as client:
            applied = await _send(
                client, "store", {"item": item_id, "revision": 7, "title": "v7"}
            )
        assert applied.json() == {"applied": True}

        await stream.wait()
        assert set(stream.rooms) == {room_id}
        async with session_factory() as session:
            rows = list(
                await session.scalars(
                    select(Message.content).where(
                        Message.room_id == room_id,
                        Message.seq > head,
                        Message.event_type == ITEM_EVENT_TYPE,
                    )
                )
            )
        assert rows == [{"item_id": item_id, "revision": 7, "removed": False}]
        listener_b.unsubscribe(room_id, stream)
    finally:
        await engine_a.dispose()
