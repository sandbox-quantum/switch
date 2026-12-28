"""Installing plug-ins with a store, a plug-in's change notices and an
agent's view of a room's items, through a whole Core app against Postgres: the gateway with
its cookie sign-in, the public route a plugin calls, and the agent operations
behind the bearer middleware."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.operations.definitions import PLUGIN_OPERATIONS
from switch_core.bridges.agent.operations.registry import (
    disable_operation_group,
    enable_operation_group,
)
from switch_core.db.models import (
    Agent,
    ApiKey,
    Client,
    Message,
    Plugin,
    Room,
    RoomItem,
    User,
    room_agents,
)
from switch_core.gateway.plugins import plugin_error_response
from switch_core.gateway.plugins import router as plugins_router
from switch_core.messages.recorded_types import ITEM_EVENT_TYPE
from switch_core.plugins.item_files import FileLimits, ItemFiles
from switch_core.plugins.items import RoomItems
from switch_core.plugins.manifest import PluginError
from switch_core.plugins.notices import (
    CHANGED_PATH,
    SKEW_SECONDS,
    create_plugin_notice_router,
    notice_signature,
)
from switch_core.plugins.packages import PluginPackages
from switch_core.plugins.passes import verify_pass
from switch_core.plugins.service import Plugins
from switch_core.plugins.urls import installed_app_urls
from tests.routing import router_on
from tests.switch_core.management.harness import (
    Harness,
    add_admin,
    add_member,
    bearer,
    build_harness,
    cookies_for,
)

ITEM_TYPES = [
    {
        "name": "design",
        "instructions": "Open the design at {url}/designs/{ref} with the pass.",
        "accesses": ["read", "write"],
    }
]
BASE_URL = "http://127.0.0.1:8100"
MANIFEST = {
    "slug": "store",
    "name": "Store",
    "items": {"baseUrl": BASE_URL, "types": ITEM_TYPES},
}


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Harness]:
    harness = build_harness(session_factory)
    items = RoomItems(
        session_factory=session_factory,
        router=router_on(session_factory),
        keyring=harness.protocol.config.keyring,
        apps_url=None,
    )
    plugins = Plugins(
        session_factory=session_factory,
        keyring=harness.protocol.config.keyring,
        urls=installed_app_urls(session_factory, enabled=True, apps_url=None),
        apps_url=None,
    )
    harness.gateway_app.state.room_items = items
    harness.gateway_app.state.item_files = ItemFiles(
        room_items=items,
        session_factory=session_factory,
        object_store=None,
        limits=FileLimits(
            through_switch_max_bytes=1024 * 1024,
            object_max_bytes=1024 * 1024,
            item_max_files=10,
        ),
    )
    harness.gateway_app.state.plugins = plugins
    harness.gateway_app.state.plugin_packages = PluginPackages(
        plugins=plugins,
        keyring=harness.protocol.config.keyring,
        apps_url=None,
        max_bytes=1024 * 1024,
    )
    harness.protocol.room_items = items
    harness.protocol.plugins = plugins
    harness.gateway_app.add_exception_handler(PluginError, plugin_error_response)
    harness.gateway_app.include_router(plugins_router, prefix="/plugins")
    harness.app.include_router(create_plugin_notice_router(items))
    previous = op_context._protocol
    op_context.init_operations_protocol(harness.protocol)
    enable_operation_group(PLUGIN_OPERATIONS)
    try:
        yield harness
    finally:
        disable_operation_group(PLUGIN_OPERATIONS)
        op_context._protocol = previous


@pytest.fixture
async def client(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    async with harness.client() as client:
        yield client


async def _install(client: httpx.AsyncClient, admin: User) -> dict[str, Any]:
    response = await client.post(
        "/gateway/plugins", json=MANIFEST, cookies=cookies_for(admin)
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


async def _room_with_item(harness: Harness, plugin_id: str) -> tuple[str, str]:
    """A room with an item of the plugin's in it, and the workspace's system
    client to write its changes."""
    async with harness.session_factory() as session:
        session.add(
            Client(
                type="admin",
                transport_user_id="@switch-admin:test",
                display_name="admin",
            )
        )
        room = Room(transport_room_id="!items:test", name="items", description="")
        session.add(room)
        await session.flush()
        item = RoomItem(
            room_id=room.id,
            plugin_id=plugin_id,
            type="design",
            ref="design-1",
            title="Home",
            summary={},
            revision=0,
            created_by=None,
        )
        session.add(item)
        await session.commit()
        return room.id, item.id


def _code(response: httpx.Response) -> str:
    return str(response.json()["detail"]["code"])


# ── Installing ───────────────────────────────────────────────────────────────


async def test_an_admin_installs_a_plugin_and_sees_its_secret_once(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    admin = await add_admin(harness.session_factory, "ada")
    member = await add_member(harness.session_factory, "bo")

    registered = await _install(client, admin)
    plugin = registered["plugin"]
    assert len(registered["secret"]) >= 40
    assert {k: v for k, v in plugin.items() if k not in ("pluginId", "createdAt")} == {
        "slug": "store",
        "name": "Store",
        "description": None,
        "store": {
            "baseUrl": BASE_URL,
            "itemTypes": ITEM_TYPES,
            "relayUrl": None,
            "kept": False,
            "openPaths": [],
            "selfCheckedPaths": [],
        },
        "urls": [],
        "roomKinds": [],
        "actions": [],
        "agents": [],
        "settings": {},
        "declared": False,
        "hosted": False,
        "liveVersion": None,
        "hasSource": False,
        "previewUrlTemplate": None,
        "madeBy": None,
        "canManage": True,
        "about": {"howItWorks": [], "color": None, "cover": None},
        "setup": [],
        "needsSetup": 0,
    }
    async with harness.session_factory() as session:
        stored = await session.scalar(
            select(Plugin).where(Plugin.id == plugin["pluginId"])
        )
        assert stored is not None
        assert stored.encrypted_secret is not None
        assert registered["secret"] not in stored.encrypted_secret
        assert (
            harness.protocol.config.keyring.decrypt(stored.encrypted_secret)
            == registered["secret"]
        )

    listed = await client.get("/gateway/plugins", cookies=cookies_for(member))
    assert listed.status_code == 200
    # A member sees the same plug-in, but may not manage it.
    assert listed.json() == {"plugins": [{**plugin, "canManage": False}]}
    assert registered["secret"] not in listed.text


async def test_only_an_admin_installs_rotates_or_removes_a_plugin(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    admin = await add_admin(harness.session_factory, "ada")
    member = await add_member(harness.session_factory, "bo")

    refused = await client.post(
        "/gateway/plugins", json=MANIFEST, cookies=cookies_for(member)
    )
    assert (refused.status_code, _code(refused)) == (403, "NOT_AN_ADMIN")
    first = await _install(client, admin)
    for method, path, code in (
        ("POST", "/gateway/plugins/store/secret", "NOT_AN_ADMIN"),
        ("DELETE", "/gateway/plugins/store", "NOT_A_MANAGER"),
    ):
        response = await client.request(method, path, cookies=cookies_for(member))
        assert (response.status_code, _code(response)) == (403, code)

    rotated = await client.post(
        "/gateway/plugins/store/secret", cookies=cookies_for(admin)
    )
    assert rotated.status_code == 200
    assert rotated.json()["secret"] != first["secret"]
    assert rotated.json()["plugin"]["pluginId"] == first["plugin"]["pluginId"]

    removed = await client.delete("/gateway/plugins/store", cookies=cookies_for(admin))
    assert removed.status_code == 204
    listed = await client.get("/gateway/plugins", cookies=cookies_for(admin))
    assert listed.json() == {"plugins": []}
    gone = await client.delete("/gateway/plugins/store", cookies=cookies_for(admin))
    assert (gone.status_code, _code(gone)) == (404, "NO_SUCH_PLUGIN")


async def test_a_plugin_is_installed_once_and_must_describe_itself(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    admin = await add_admin(harness.session_factory, "ada")
    await _install(client, admin)
    again = await client.post(
        "/gateway/plugins", json=MANIFEST, cookies=cookies_for(admin)
    )
    assert (again.status_code, _code(again)) == (409, "PLUGIN_EXISTS")

    for change in (
        {"slug": "Not A Slug"},
        {
            "slug": "other",
            "items": {"baseUrl": "ftp://example.test", "types": ITEM_TYPES},
        },
        {
            "slug": "other",
            "items": {
                "baseUrl": BASE_URL,
                "types": [{"name": "design", "instructions": "", "accesses": ["read"]}],
            },
        },
    ):
        bad = await client.post(
            "/gateway/plugins", json={**MANIFEST, **change}, cookies=cookies_for(admin)
        )
        assert (bad.status_code, _code(bad)) == (422, "INVALID_PLUGIN"), change


# ── Change notices ───────────────────────────────────────────────────────────


class _Notices:
    def __init__(self, client: httpx.AsyncClient, plugin_id: str, secret: str) -> None:
        self.client = client
        self.plugin_id = plugin_id
        self.secret = secret

    async def send(
        self,
        body: dict[str, Any],
        *,
        secret: str | None = None,
        sent_at: int | None = None,
        plugin_id: str | None = None,
    ) -> httpx.Response:
        raw = json.dumps(body).encode()
        timestamp = str(sent_at if sent_at is not None else int(time.time()))
        return await self.client.post(
            CHANGED_PATH,
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Switch-Plugin": plugin_id or self.plugin_id,
                "X-Switch-Timestamp": timestamp,
                "X-Switch-Signature": notice_signature(
                    secret or self.secret, timestamp, raw
                ),
            },
        )


async def _item(harness: Harness, item_id: str) -> RoomItem:
    async with harness.session_factory() as session:
        item = await session.scalar(select(RoomItem).where(RoomItem.id == item_id))
        assert item is not None
        return item


async def _item_rows(harness: Harness, room_id: str) -> list[dict[str, Any]]:
    async with harness.session_factory() as session:
        rows = await session.scalars(
            select(Message.content)
            .where(Message.room_id == room_id, Message.event_type == ITEM_EVENT_TYPE)
            .order_by(Message.seq)
        )
        return [dict(row) for row in rows]


async def test_a_signed_notice_of_a_newer_revision_is_applied_once(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    admin = await add_admin(harness.session_factory, "ada")
    registered = await _install(client, admin)
    room_id, item_id = await _room_with_item(harness, registered["plugin"]["pluginId"])
    notices = _Notices(client, registered["plugin"]["pluginId"], registered["secret"])
    body = {"item": item_id, "revision": 2, "summary": {"pages": 3}, "title": "Home v2"}

    applied = await notices.send(body)
    assert applied.status_code == 200, applied.text
    assert applied.json() == {"applied": True}
    item = await _item(harness, item_id)
    assert (item.revision, item.summary, item.title) == (2, {"pages": 3}, "Home v2")
    assert await _item_rows(harness, room_id) == [
        {"item_id": item_id, "revision": 2, "removed": False}
    ]

    replayed = await notices.send(body)
    assert replayed.json() == {"applied": False}
    stale = await notices.send({"item": item_id, "revision": 1, "title": "old"})
    assert stale.json() == {"applied": False}
    item = await _item(harness, item_id)
    assert (item.revision, item.title) == (2, "Home v2")
    assert len(await _item_rows(harness, room_id)) == 1

    newer = await notices.send({"item": item_id, "revision": 3})
    assert newer.json() == {"applied": True}
    item = await _item(harness, item_id)
    assert (item.revision, item.summary, item.title) == (3, {"pages": 3}, "Home v2")


async def test_a_replayed_capture_is_refused_once_it_is_old(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """A captured notice played back later fails the clock check even where
    its revision would still be newer than the one held."""
    admin = await add_admin(harness.session_factory, "ada")
    registered = await _install(client, admin)
    _, item_id = await _room_with_item(harness, registered["plugin"]["pluginId"])
    notices = _Notices(client, registered["plugin"]["pluginId"], registered["secret"])

    late = await notices.send(
        {"item": item_id, "revision": 5},
        sent_at=int(time.time()) - SKEW_SECONDS - 5,
    )
    assert (late.status_code, _code(late)) == (401, "BAD_SIGNATURE")
    early = await notices.send(
        {"item": item_id, "revision": 5},
        sent_at=int(time.time()) + SKEW_SECONDS + 5,
    )
    assert early.status_code == 401
    assert (await _item(harness, item_id)).revision == 0


async def test_an_unsigned_or_wrongly_signed_notice_is_refused(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    admin = await add_admin(harness.session_factory, "ada")
    registered = await _install(client, admin)
    _, item_id = await _room_with_item(harness, registered["plugin"]["pluginId"])
    notices = _Notices(client, registered["plugin"]["pluginId"], registered["secret"])

    wrong = await notices.send({"item": item_id, "revision": 1}, secret="not-it")
    assert (wrong.status_code, _code(wrong)) == (401, "BAD_SIGNATURE")
    unsigned = await client.post(
        CHANGED_PATH,
        json={"item": item_id, "revision": 1},
        headers={"X-Switch-Plugin": registered["plugin"]["pluginId"]},
    )
    assert (unsigned.status_code, _code(unsigned)) == (401, "UNSIGNED")
    unknown = await notices.send({"item": item_id, "revision": 1}, plugin_id="nobody")
    assert (unknown.status_code, _code(unknown)) == (404, "NO_SUCH_PLUGIN")
    assert (await _item(harness, item_id)).revision == 0


async def test_a_plugin_cannot_change_another_plugins_item(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    admin = await add_admin(harness.session_factory, "ada")
    registered = await _install(client, admin)
    _, item_id = await _room_with_item(harness, registered["plugin"]["pluginId"])
    other = await client.post(
        "/gateway/plugins",
        json={**MANIFEST, "slug": "other"},
        cookies=cookies_for(admin),
    )
    assert other.status_code == 201
    notices = _Notices(
        client, other.json()["plugin"]["pluginId"], other.json()["secret"]
    )

    refused = await notices.send({"item": item_id, "revision": 9})
    assert (refused.status_code, _code(refused)) == (404, "NO_SUCH_ITEM")
    assert (await _item(harness, item_id)).revision == 0


# ── Agents ───────────────────────────────────────────────────────────────────


async def _agent(
    harness: Harness, owner: User, room_id: str | None
) -> tuple[str, dict[str, str]]:
    key = secrets.token_urlsafe(32)
    async with harness.session_factory() as session:
        client = Client(
            type="agent", transport_user_id="@helper:test", display_name="helper"
        )
        api_key = ApiKey(
            type="agent",
            key_hash=hashlib.sha256(key.encode()).hexdigest(),
            encrypted_key="",
            label="helper",
            user_id=owner.id,
        )
        session.add_all([client, api_key])
        await session.flush()
        agent = Agent(
            name="helper",
            description="helper",
            agent_type="auto_session",
            connector_type="claude_code",
            integration_profile={"connection_model": "auto_session"},
            client_id=client.id,
            api_key_id=api_key.id,
            owner_id=owner.id,
        )
        session.add(agent)
        await session.flush()
        if room_id is not None:
            await session.execute(
                insert(room_agents).values(room_id=room_id, agent_id=agent.id)
            )
        await session.commit()
        return agent.id, bearer(key)


async def _op(
    client: httpx.AsyncClient,
    agent_id: str,
    headers: dict[str, str],
    operation: str,
    body: dict[str, Any],
) -> httpx.Response:
    return await client.post(
        f"/agents/{agent_id}/ops/{operation}", json=body, headers=headers
    )


async def test_an_agent_in_the_room_lists_its_items_and_gets_a_pass(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    admin = await add_admin(harness.session_factory, "ada")
    registered = await _install(client, admin)
    room_id, item_id = await _room_with_item(harness, registered["plugin"]["pluginId"])
    agent_id, as_agent = await _agent(harness, admin, room_id)

    listed = await _op(
        client, agent_id, as_agent, "list_room_items", {"room_id": room_id}
    )
    assert listed.status_code == 200, listed.text
    result = listed.json()["result"]
    [item] = result["items"]
    assert {k: v for k, v in item.items() if k != "updated_at"} == {
        "item_id": item_id,
        "plugin": "store",
        "type": "design",
        "ref": "design-1",
        "title": "Home",
        "summary": {},
        "revision": 0,
    }
    assert result["item_types"] == [
        {
            "plugin": "store",
            "type": "design",
            "instructions": ITEM_TYPES[0]["instructions"],
            "accesses": ["read", "write"],
        }
    ]

    detail = await _op(
        client, agent_id, as_agent, "get_room_detail", {"room_id": room_id}
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["result"]["items"] == result["items"]
    assert detail.json()["result"]["item_types"] == result["item_types"]

    issued = await _op(
        client,
        agent_id,
        as_agent,
        "get_item_pass",
        {"item_id": item_id, "access": "write"},
    )
    assert issued.status_code == 200, issued.text
    body = issued.json()["result"]
    # Through Switch's relay, at the address the agent reached Switch at.
    assert body["url"] == (
        f"{str(client.base_url).rstrip('/')}/plugins/v1/stores/"
        f"{registered['plugin']['pluginId']}"
    )
    claims = verify_pass(registered["secret"], body["pass"], int(time.time()))
    assert (claims.item, claims.room, claims.access, claims.sub, claims.sub_kind) == (
        item_id,
        room_id,
        "write",
        agent_id,
        "agent",
    )
    assert (claims.plugin, claims.plugin_slug) == (
        registered["plugin"]["pluginId"],
        "store",
    )

    refused = await _op(
        client,
        agent_id,
        as_agent,
        "get_item_pass",
        {"item_id": item_id, "access": "admin"},
    )
    assert refused.status_code >= 400
    assert "not 'admin'" in refused.text


async def test_an_agent_outside_the_room_gets_neither_items_nor_a_pass(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    admin = await add_admin(harness.session_factory, "ada")
    registered = await _install(client, admin)
    room_id, item_id = await _room_with_item(harness, registered["plugin"]["pluginId"])
    agent_id, as_agent = await _agent(harness, admin, None)

    listed = await _op(
        client, agent_id, as_agent, "list_room_items", {"room_id": room_id}
    )
    assert listed.status_code == 403, listed.text
    issued = await _op(
        client,
        agent_id,
        as_agent,
        "get_item_pass",
        {"item_id": item_id, "access": "read"},
    )
    assert issued.status_code == 403, issued.text
    assert "pass" not in issued.json().get("result", {})
    added = await _op(
        client,
        agent_id,
        as_agent,
        "add_room_item",
        {"room_id": room_id, "plugin": "store", "type": "design", "title": "Menu"},
    )
    assert added.status_code == 403, added.text


async def test_an_agent_in_the_room_adds_an_item(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    admin = await add_admin(harness.session_factory, "ada")
    registered = await _install(client, admin)
    room_id, item_id = await _room_with_item(harness, registered["plugin"]["pluginId"])
    agent_id, as_agent = await _agent(harness, admin, room_id)

    added = await _op(
        client,
        agent_id,
        as_agent,
        "add_room_item",
        {"room_id": room_id, "plugin": "store", "type": "design", "title": "Menu"},
    )
    assert added.status_code == 200, added.text
    new = added.json()["result"]
    assert (new["plugin"], new["type"], new["title"], new["revision"]) == (
        "store",
        "design",
        "Menu",
        0,
    )

    listed = await _op(
        client, agent_id, as_agent, "list_room_items", {"room_id": room_id}
    )
    titles = {
        item["item_id"]: item["title"] for item in listed.json()["result"]["items"]
    }
    assert titles == {item_id: "Home", new["item_id"]: "Menu"}

    refused = await _op(
        client,
        agent_id,
        as_agent,
        "add_room_item",
        {"room_id": room_id, "plugin": "store", "type": "dataset", "title": "Nope"},
    )
    assert refused.status_code >= 400
    assert "keeps no items of type" in refused.text
