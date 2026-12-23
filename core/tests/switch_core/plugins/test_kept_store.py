"""The store Switch keeps for a plug-in with none of its own, against real
Postgres: an agent publishes an item's version with the shipped script's own
request, people and agents open it, and a page runs only on the apps address.
"""

from __future__ import annotations

import importlib.util
import io
import time
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.db.models import (
    Message,
    Plugin,
    PluginBlob,
    PluginFile,
    Room,
    RoomItem,
)
from switch_core.messages.recorded_types import ITEM_EVENT_TYPE
from switch_core.plugins.items import KnownPlugin, issue_pass, store_url_for_people
from switch_core.plugins.kept_store import (
    INERT_SANDBOX,
    PUBLISH_SCRIPT,
    RUNNING_SANDBOX,
    VIEW_TOKEN_SECONDS,
    ViewClaims,
    ViewTokenInvalid,
    create_kept_store_router,
    sign_view_token,
    verify_view_token,
)
from switch_core.plugins.manifest import ItemType, PluginError
from switch_core.plugins.passes import PassClaims, sign_pass
from switch_core.plugins.relay import (
    create_plugin_relay_router,
    kept_store_url,
    relay_url,
)
from switch_core.plugins.views import RoomItemView
from tests.conftest import TEST_KEYRING
from tests.switch_core.plugins.conftest import (
    APPS_HOST,
    APPS_URL,
    PACKAGE_MAX_BYTES,
    TENANT,
    World,
)
from tests.switch_core.plugins.packaging import ITEM_TYPES, zip_of

PAGE = b"<!doctype html><title>Home</title><script src=app.js></script>"
SCRIPT = b"document.title = 'run'"
SITE = {"index.html": PAGE, "app.js": SCRIPT, "about/index.html": b"<p>about"}
# Where an agent reaches Switch: its API address, which may be the dashboard's.
SWITCH = {"host": "switch.example.com"}
COOKIE = {"cookie": "switch_auth=session-token"}


@dataclass
class Kept:
    world: World
    plugin_id: str
    secret: str
    room: Room
    item: RoomItem
    prefix: str

    def token(self, access: str = "write", **overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "plugin": self.plugin_id,
            "plugin_slug": "pages",
            "tenant": TENANT,
            "room": self.room.id,
            "item": self.item.id,
            "ref": self.item.ref,
            "type": "page",
            "access": access,
            "sub": self.world.buddy.id,
            "sub_kind": "agent",
            "iat": now,
            "exp": now + 300,
            **overrides,
        }
        return sign_pass(self.secret, PassClaims(**claims))

    async def publish(self, files: dict[str, bytes], **headers: str) -> httpx.Response:
        return await self.world.client.post(
            f"{self.prefix}/items/{self.item.ref}/versions",
            content=zip_of(files),
            headers={
                "authorization": f"Bearer {self.token()}",
                "content-type": "application/zip",
                **SWITCH,
                **headers,
            },
        )

    async def get(self, path: str, host: dict[str, str]) -> httpx.Response:
        return await self.world.client.get(f"{self.prefix}{path}", headers=host)

    async def revision(self) -> int:
        async with self.world.factory() as session:
            item = await session.get(RoomItem, (TENANT, self.item.id))
            assert item is not None
            return item.revision


async def _room(world: World, name: str) -> Room:
    async with world.factory() as session:
        room = Room(transport_room_id=f"!{name}:switch.test", name=name, description="")
        session.add(room)
        await session.commit()
        return room


@pytest.fixture
async def kept(world: World) -> Kept:
    installed = await world.client.post(
        "/plugins",
        json={
            "slug": "pages",
            "name": "Pages",
            "items": {"store": "switch", "types": ITEM_TYPES},
        },
        headers=world.as_user(world.admin),
    )
    assert installed.status_code == 201, installed.text
    plugin_id = installed.json()["plugin"]["pluginId"]
    # The install shows no secret for a store Switch keeps: it is read as
    # Switch reads it, from the plug-in's row.
    async with world.factory() as session:
        plugin = await session.get(Plugin, (TENANT, plugin_id))
        assert plugin is not None and plugin.encrypted_secret is not None
        secret = TEST_KEYRING.decrypt(plugin.encrypted_secret)
    room = await _room(world, "pages")
    item, _ = await world.items.create_item(
        TENANT,
        room,
        plugin_slug="pages",
        type_="page",
        ref="home",
        title="Home",
        summary={},
        created_by=world.alice.id,
    )
    return Kept(
        world=world,
        plugin_id=plugin_id,
        secret=secret,
        room=room,
        item=item,
        prefix=f"/plugins/v1/kept/{plugin_id}",
    )


def _publish_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("kept_publish", PUBLISH_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── Publishing ───────────────────────────────────────────────────────────────


async def test_the_publish_script_is_served_open_and_as_shipped(kept: Kept) -> None:
    served = await kept.get("/publish.py", SWITCH)
    assert served.status_code == 200
    assert served.content == PUBLISH_SCRIPT.read_bytes()
    assert served.headers["cache-control"] == "no-store"
    assert served.headers["content-type"].startswith("text/x-python")
    assert b"/items/{item_ref(token)}/versions" in served.content


async def test_what_the_script_zips_and_sends_is_published(
    kept: Kept, tmp_path: Path
) -> None:
    """The script's own zip, sent to the address the script builds, with the
    headers it sends; its answer is the one the script prints."""
    script = _publish_script()
    for path, data in SITE.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes(data)
    (tmp_path / ".publish-pass").write_text("never uploaded")
    token = kept.token()
    assert script.item_ref(token) == "home"

    published = await kept.world.client.post(
        f"{kept.prefix}/items/{script.item_ref(token)}/versions",
        content=script.zipped(tmp_path),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/zip",
            **SWITCH,
        },
    )
    assert published.status_code == 201, published.text
    assert published.json() == {
        "version": 1,
        "files": 3,
        "bytes": sum(len(data) for data in SITE.values()),
    }
    # The room is told, as an outside store's notice would tell it.
    async with kept.world.factory() as session:
        item = await session.get(RoomItem, (TENANT, kept.item.id))
        assert item is not None
        assert (item.revision, item.summary) == (1, published.json())
        events = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.room_id == kept.room.id, Message.event_type == ITEM_EVENT_TYPE
            )
        )
        assert events == 2


async def test_each_publish_is_the_next_version(kept: Kept) -> None:
    assert (await kept.publish(SITE)).json()["version"] == 1
    assert (await kept.publish({"index.html": b"<p>two"})).json()["version"] == 2
    assert await kept.revision() == 2
    whole = await kept.publish({"site/index.html": b"<p>three", "site/a.js": b"1"})
    assert whole.json() == {"version": 3, "files": 2, "bytes": 9}


async def test_a_publish_needs_a_write_pass_for_that_item(kept: Kept) -> None:
    url = f"{kept.prefix}/items/home/versions"
    body = zip_of(SITE)

    async def post(token: str | None, path: str = url) -> httpx.Response:
        headers = dict(SWITCH)
        if token is not None:
            headers["authorization"] = f"Bearer {token}"
        return await kept.world.client.post(path, content=body, headers=headers)

    refusals = [
        (await post(None), 401, "write pass"),
        (await post("v1.not.a-pass"), 401, ""),
        (await post(kept.token("read")), 403, "for reading"),
        (await post(kept.token(exp=int(time.time()) - 1)), 401, "expired"),
        (await post(kept.token(plugin="another")), 401, "this plug-in"),
        (await post(kept.token(tenant="another")), 401, "this plug-in"),
        (
            await post(sign_pass("x" * 43, PassClaims(**_claims(kept)))),
            401,
            "not signed",
        ),
        (
            await post(kept.token(), f"{kept.prefix}/items/other/versions"),
            403,
            "'home'",
        ),
        (await post(kept.token(item="no-such-item")), 404, "no such item"),
    ]
    for refused, status, said in refusals:
        assert refused.status_code == status, refused.text
        # The script prints a refusal's `detail` when it is a string.
        assert isinstance(refused.json()["detail"], str)
        assert said in refused.json()["detail"]
        assert refused.headers["content-security-policy"] == INERT_SANDBOX
    assert await kept.revision() == 0


def _claims(kept: Kept) -> dict[str, Any]:
    now = int(time.time())
    return {
        "plugin": kept.plugin_id,
        "plugin_slug": "pages",
        "tenant": TENANT,
        "room": kept.room.id,
        "item": kept.item.id,
        "ref": "home",
        "type": "page",
        "access": "write",
        "sub": "a1",
        "sub_kind": "agent",
        "iat": now,
        "exp": now + 300,
    }


async def test_a_zip_that_breaks_a_rule_is_refused_and_nothing_is_kept(
    kept: Kept,
) -> None:
    link = io.BytesIO()
    with zipfile.ZipFile(link, "w") as archive:
        archive.writestr("index.html", PAGE)
        info = zipfile.ZipInfo("link")
        info.external_attr = 0o120777 << 16
        archive.writestr(info, "/etc/passwd")
    cases: list[tuple[bytes, int, str]] = [
        (b"not a zip", 422, "not a zip"),
        (zip_of({"page.html": PAGE}), 422, "no index.html at its top"),
        (zip_of({"index.html": PAGE, "../up.html": b"x"}), 422, "'../up.html'"),
        (link.getvalue(), 422, "symbolic link"),
        (
            zip_of({"index.html": b"0" * (PACKAGE_MAX_BYTES + 1)}),
            413,
            f"{PACKAGE_MAX_BYTES:,} bytes",
        ),
    ]
    for body, status, said in cases:
        refused = await kept.world.client.post(
            f"{kept.prefix}/items/home/versions",
            content=body,
            headers={"authorization": f"Bearer {kept.token()}", **SWITCH},
        )
        assert refused.status_code == status, refused.text
        assert said in refused.json()["detail"]
    assert await kept.revision() == 0
    async with kept.world.factory() as session:
        assert await session.scalar(select(func.count()).select_from(PluginFile)) == 0


async def test_a_read_only_room_takes_no_version_and_keeps_no_file(kept: Kept) -> None:
    async with kept.world.factory() as session:
        room = await session.get(Room, kept.room.id)
        assert room is not None
        room.archived_at = datetime.now(UTC)
        await session.commit()
    refused = await kept.publish(SITE)
    assert refused.status_code == 409, refused.text
    assert await kept.revision() == 0
    async with kept.world.factory() as session:
        assert await session.scalar(select(func.count()).select_from(PluginFile)) == 0


# ── Viewing ──────────────────────────────────────────────────────────────────


async def _view(kept: Kept, host: dict[str, str], path: str = "") -> str:
    """Follow a pass to the version it shows, as a browser or an agent does."""
    opened = await kept.get(f"/view/{kept.token('read')}{path}", host)
    assert opened.status_code == 303, opened.text
    assert opened.headers["cache-control"] == "no-store"
    location = opened.headers["location"]
    assert location.startswith(f"{kept.prefix}/v/vt1.")
    return location.removeprefix(kept.prefix)


async def test_a_pass_opens_the_latest_version_through_a_view_token(kept: Kept) -> None:
    nothing = await kept.get(f"/view/{kept.token('read')}", APPS_HOST)
    assert nothing.status_code == 200
    assert "Nothing is published yet" in nothing.text

    await kept.publish({"index.html": b"<p>one"})
    await kept.publish(SITE)
    location = await _view(kept, APPS_HOST)
    assert location.endswith("/")
    page = await kept.get(location, APPS_HOST)
    assert (page.status_code, page.content) == (200, PAGE)
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    assert (await kept.get(f"{location}app.js", APPS_HOST)).content == SCRIPT
    # A folder is its index.
    assert (await kept.get(f"{location}about/", APPS_HOST)).content == b"<p>about"
    missing = await kept.get(f"{location}gone.js", APPS_HOST)
    assert missing.status_code == 404
    # A path after the pass is kept, and a write pass opens it as well.
    deep = await _view(kept, APPS_HOST, "/about/index.html")
    assert (await kept.get(deep, APPS_HOST)).content == b"<p>about"
    with_write = await kept.get(f"/view/{kept.token('write')}", APPS_HOST)
    assert with_write.status_code == 303

    bare = await kept.get(location.rstrip("/"), APPS_HOST)
    assert bare.status_code == 308
    assert bare.headers["location"] == f"{kept.prefix}{location}"


async def test_a_view_token_names_one_version_of_one_item_for_an_hour(
    kept: Kept,
) -> None:
    await kept.publish({"index.html": b"<p>one"})
    first = await _view(kept, APPS_HOST)
    await kept.publish({"index.html": b"<p>two"})
    assert (await kept.get(first, APPS_HOST)).content == b"<p>one"
    assert (
        await kept.get(await _view(kept, APPS_HOST), APPS_HOST)
    ).content == b"<p>two"

    now = int(time.time())
    token = sign_view_token(kept.secret, ViewClaims(kept.item.id, 2, now + 60))
    assert verify_view_token(kept.secret, token, now) == ViewClaims(
        kept.item.id, 2, now + 60
    )
    assert VIEW_TOKEN_SECONDS == 3600
    for bad, secret, at in (
        (token, kept.secret, now + 60),
        (token, "another-secret", now),
        (token[:-2] + "zz", kept.secret, now),
        (kept.token("read"), kept.secret, now),
        ("vt1.e30.e30", kept.secret, now),
    ):
        with pytest.raises(ViewTokenInvalid):
            verify_view_token(secret, bad, at)

    expired = sign_view_token(kept.secret, ViewClaims(kept.item.id, 2, now - 1))
    refused = await kept.get(f"/v/{expired}/", APPS_HOST)
    assert refused.status_code == 401
    forged = sign_view_token("another-secret", ViewClaims(kept.item.id, 2, now + 60))
    assert (await kept.get(f"/v/{forged}/", APPS_HOST)).status_code == 401
    # A pass is no view token, and a view token no pass.
    assert (await kept.get(f"/v/{kept.token('read')}/", APPS_HOST)).status_code == 401
    assert (await kept.get(f"/view/{token}", APPS_HOST)).status_code == 401


async def test_the_latest_version_is_exported_as_a_zip(kept: Kept) -> None:
    token = kept.token("read")
    assert (await kept.get(f"/export/{token}", APPS_HOST)).status_code == 404
    await kept.publish({"index.html": b"<p>one"})
    await kept.publish(SITE)
    exported = await kept.get(f"/export/{token}?name=My%20page/..", APPS_HOST)
    assert exported.status_code == 200
    assert exported.headers["content-type"] == "application/zip"
    assert exported.headers["content-disposition"] == (
        'attachment; filename="My-page-v2.zip"'
    )
    assert exported.headers["access-control-allow-origin"] == "*"
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == SITE
    unnamed = await kept.get(f"/export/{token}", APPS_HOST)
    assert 'filename="item-v2.zip"' in unnamed.headers["content-disposition"]
    assert (await kept.get("/export/v1.not.a-pass", APPS_HOST)).status_code == 401


async def test_an_older_version_is_shown_and_exported_when_asked_for(
    kept: Kept,
) -> None:
    token = kept.token("read")
    await kept.publish({"index.html": b"<p>one"})
    await kept.publish(SITE)

    opened = await kept.get(f"/view/{token}?version=1", APPS_HOST)
    assert opened.status_code == 303, opened.text
    first = await kept.get(
        opened.headers["location"].removeprefix(kept.prefix), APPS_HOST
    )
    assert first.content == b"<p>one"

    exported = await kept.get(f"/export/{token}?version=1&name=page", APPS_HOST)
    assert 'filename="page-v1.zip"' in exported.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        assert archive.read("index.html") == b"<p>one"

    for missing in ("0", "3", "-1", "one"):
        for path in ("view", "export"):
            refused = await kept.get(f"/{path}/{token}?version={missing}", APPS_HOST)
            assert refused.status_code == 404, (path, missing)
            assert "its latest is 2" in refused.text


# ── What a page may do, and where ────────────────────────────────────────────


async def test_a_page_runs_on_the_apps_address_with_no_origin_of_its_own(
    kept: Kept,
) -> None:
    await kept.publish(SITE)
    location = await _view(kept, APPS_HOST)
    for path in (location, f"{location}app.js"):
        page = await kept.get(path, APPS_HOST)
        assert page.status_code == 200
        assert page.headers["content-security-policy"] == RUNNING_SANDBOX
        # Scripts run, in a sandbox that is never given the host's origin.
        assert "allow-scripts" in RUNNING_SANDBOX
        assert "allow-same-origin" not in RUNNING_SANDBOX
        assert page.headers["x-content-type-options"] == "nosniff"
        assert page.headers["referrer-policy"] == "no-referrer"
        assert page.headers["cache-control"] == "private, max-age=300"
        assert page.headers["access-control-allow-origin"] == "*"
    # Someone signed in to an app on the apps address may open an item there.
    signed_in = await kept.get(location, {**APPS_HOST, **COOKIE})
    assert signed_in.status_code == 200
    assert signed_in.headers["content-security-policy"] == RUNNING_SANDBOX


@pytest.mark.parametrize(
    "host", ["switch.example.com", "switch.test", "apps.example.com:8443"]
)
async def test_a_page_is_inert_on_any_other_address(kept: Kept, host: str) -> None:
    """Agents reach Switch at its API address, which on some deployments is
    the dashboard's: nothing an agent wrote may run there."""
    await kept.publish(SITE)
    elsewhere = {"host": host}
    location = await _view(kept, elsewhere)
    for path in (location, f"{location}app.js", f"{location}about/"):
        page = await kept.get(path, elsewhere)
        assert page.status_code == 200
        assert page.headers["content-security-policy"] == INERT_SANDBOX
        assert page.headers["x-content-type-options"] == "nosniff"
    for path in (
        "/publish.py",
        f"/view/{kept.token('read')}",
        f"/export/{kept.token('read')}",
        "/v/vt1.e30.e30/",
    ):
        answer = await kept.get(path, elsewhere)
        assert answer.headers["content-security-policy"] == INERT_SANDBOX, path


async def test_a_signed_in_browser_is_refused_anywhere_but_the_apps_address(
    kept: Kept,
) -> None:
    await kept.publish(SITE)
    location = await _view(kept, SWITCH)
    for path in (
        location,
        "/publish.py",
        f"/view/{kept.token('read')}",
        f"/export/{kept.token('read')}",
    ):
        refused = await kept.get(path, {**SWITCH, **COOKIE})
        assert refused.status_code == 400, path
        assert "no signed-in browser" in refused.json()["detail"]
        assert refused.headers["content-security-policy"] == INERT_SANDBOX
    refused = await kept.publish({"index.html": b"<p>two"}, **COOKIE)
    assert refused.status_code == 400
    assert await kept.revision() == 1


async def test_a_server_with_no_apps_address_serves_every_page_inert(
    kept: Kept,
) -> None:
    await kept.publish(SITE)
    app = FastAPI()
    app.include_router(
        create_kept_store_router(
            kept.world.items, kept.world.factory, apps_url=None, max_bytes=1024
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=APPS_URL
    ) as client:
        opened = await client.get(f"{kept.prefix}/view/{kept.token('read')}")
        page = await client.get(opened.headers["location"])
    assert (page.status_code, page.content) == (200, PAGE)
    assert page.headers["content-security-policy"] == INERT_SANDBOX


# ── Which store, and where it is ─────────────────────────────────────────────


async def test_only_a_plugin_whose_items_switch_keeps_has_a_kept_store(
    kept: Kept,
) -> None:
    async with kept.world.factory() as session:
        playground = await kept.world.plugins.get(session, "playground")
    for plugin_id in (playground.id, "no-such-plugin"):
        answer = await kept.world.client.get(
            f"/plugins/v1/kept/{plugin_id}/publish.py", headers=SWITCH
        )
        assert answer.status_code == 404
        assert "whose items Switch keeps" in answer.json()["detail"]


async def test_the_relay_forwards_nothing_for_a_kept_store() -> None:
    plugin = KnownPlugin(
        id="p1",
        tenant_id="t1",
        slug="pages",
        name="Pages",
        base_url=f"{APPS_URL}/plugins/v1/kept/p1",
        secret="s" * 43,
        item_types=[
            ItemType(
                name="page", instructions="", accesses=("read", "write"), kind="page"
            )
        ],
        relay_url=f"{APPS_URL}/plugins/v1/kept/p1",
        open_paths=(),
        self_checked_paths=(),
        kept=True,
    )

    class Items:
        async def plugin_by_id(self, plugin_id: str) -> KnownPlugin:
            return plugin

    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"the relay forwarded {request.url}")

    app = FastAPI()
    app.include_router(
        create_plugin_relay_router(
            Items(),  # type: ignore[arg-type]
            httpx.AsyncClient(transport=httpx.MockTransport(never)),
            1024,
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://switch.example.com"
    ) as client:
        refused = await client.get("/plugins/v1/stores/p1/publish.py")
    assert refused.status_code == 404
    assert "keeps plug-in 'pages'" in refused.json()["detail"]


async def test_people_are_sent_to_the_apps_address_and_agents_to_their_own(
    kept: Kept,
) -> None:
    async with kept.world.factory() as session:
        item, plugin = await kept.world.items.item_in_room(
            session, kept.room.id, kept.item.id
        )
    for_person = kept.world.items.issue_pass(
        item, plugin, access="read", subject=kept.world.alice.id, subject_kind="user"
    )
    assert for_person.url == f"{APPS_URL}{kept.prefix}"
    opened = await kept.get(f"/view/{for_person.token}", APPS_HOST)
    assert opened.status_code == 200

    protocol = kept.world.protocol
    protocol.config = type(
        "Config",
        (),
        {"keyring": TEST_KEYRING, "https_hosts": frozenset({"switch.example.com"})},
    )()
    protocol._bound_session = kept.world.factory

    async def in_the_room(agent_id: str, room_id: str) -> None:
        assert (agent_id, room_id) == (kept.world.buddy.id, kept.room.id)

    protocol.require_room_member = in_the_room
    for_agent = await AgentCore.get_item_pass(
        protocol,
        kept.world.buddy.id,
        kept.item.id,
        "write",
        switch_url="http://switch.example.com/",
    )
    assert for_agent["url"] == f"https://switch.example.com{kept.prefix}"
    published = await kept.world.client.post(
        f"{kept.prefix}/items/home/versions",
        content=zip_of(SITE),
        headers={"authorization": f"Bearer {for_agent['pass']}", **SWITCH},
    )
    assert published.status_code == 201, published.text


def test_an_agents_address_for_a_kept_store_is_where_it_reached_switch() -> None:
    hosts = frozenset({"switch.private.example"})
    assert kept_store_url("http://10.0.0.5:8000/", "p1", frozenset()) == (
        "http://10.0.0.5:8000/plugins/v1/kept/p1"
    )
    assert kept_store_url("http://switch.private.example:80", "p1", hosts) == (
        "https://switch.private.example/plugins/v1/kept/p1"
    )
    # An outside store's address is unchanged.
    assert relay_url("http://10.0.0.5:8000/", "p1", frozenset()) == (
        "http://10.0.0.5:8000/plugins/v1/stores/p1"
    )


async def test_with_no_apps_address_a_person_gets_no_pass_to_a_kept_item(
    kept: Kept,
) -> None:
    async with kept.world.factory() as session:
        item, plugin = await kept.world.items.item_in_room(
            session, kept.room.id, kept.item.id
        )
    with pytest.raises(PluginError) as refused:
        issue_pass(
            TEST_KEYRING,
            item,
            plugin,
            access="read",
            subject=kept.world.alice.id,
            subject_kind="user",
            url=lambda plugin: store_url_for_people(plugin, None),
        )
    assert refused.value.code == "NO_APPS_ADDRESS"
    assert "PLUGIN_APPS_URL" in refused.value.message


# ── What goes with an item ───────────────────────────────────────────────────


async def test_an_items_files_go_with_the_item_and_with_the_plugin(kept: Kept) -> None:
    async def counts() -> tuple[int, int]:
        async with kept.world.factory() as session:
            files = await session.scalar(select(func.count()).select_from(PluginFile))
            blobs = await session.scalar(select(func.count()).select_from(PluginBlob))
            return files or 0, blobs or 0

    await kept.publish(SITE)
    other, _ = await kept.world.items.create_item(
        TENANT,
        kept.room,
        plugin_slug="pages",
        type_="page",
        ref="other",
        title="Other",
        summary={},
        created_by=kept.world.alice.id,
    )
    published = await kept.world.client.post(
        f"{kept.prefix}/items/other/versions",
        content=zip_of({"index.html": PAGE, "other.js": b"2"}),
        headers={
            "authorization": f"Bearer {kept.token(item=other.id, ref='other')}",
            **SWITCH,
        },
    )
    assert published.status_code == 201, published.text
    # Five files, and the page both items share kept once.
    assert await counts() == (5, 4)

    location = await _view(kept, APPS_HOST)
    await kept.world.items.delete_item(TENANT, kept.room, kept.item.id)
    assert await counts() == (2, 2)
    assert (await kept.get(location, APPS_HOST)).status_code == 404

    removed = await kept.world.client.delete(
        "/plugins/pages", headers=kept.world.as_user(kept.world.admin)
    )
    assert removed.status_code == 204
    assert await counts() == (0, 0)


async def test_installing_it_shows_no_secret_and_keeps_one(world: World) -> None:
    """Nobody outside Switch signs a kept store's passes, so the secret an
    install makes is kept encrypted and shown to nobody; changing the plug-in
    keeps it and shows none either."""
    manifest = {
        "slug": "notes",
        "name": "Notes",
        "items": {"store": "switch", "types": ITEM_TYPES},
    }
    installed = await world.client.post(
        "/plugins", json=manifest, headers=world.as_user(world.admin)
    )
    assert installed.status_code == 201, installed.text
    assert installed.json()["secret"] is None
    plugin_id = installed.json()["plugin"]["pluginId"]
    address = f"{APPS_URL}/plugins/v1/kept/{plugin_id}"
    assert installed.json()["plugin"]["store"]["baseUrl"] == address
    assert installed.json()["plugin"]["store"]["kept"] is True

    async def stored() -> tuple[str | None, str]:
        async with world.factory() as session:
            plugin = await session.get(Plugin, (TENANT, plugin_id))
            assert plugin is not None and plugin.encrypted_secret is not None
            assert plugin.relay_url is None
            return plugin.base_url, TEST_KEYRING.decrypt(plugin.encrypted_secret)

    stored_address, secret = await stored()
    assert stored_address == address
    assert len(secret) >= 40

    changed = await world.client.put(
        "/plugins/notes",
        json={**manifest, "name": "Notes two"},
        headers=world.as_user(world.admin),
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["secret"] is None
    assert changed.json()["plugin"]["pluginId"] == plugin_id
    assert changed.json()["plugin"]["store"]["baseUrl"] == address
    assert await stored() == (address, secret)


async def test_the_item_is_shown_with_the_kept_stores_address(kept: Kept) -> None:
    async with kept.world.factory() as session:
        item, plugin = await kept.world.items.item_in_room(
            session, kept.room.id, kept.item.id
        )
    shown = RoomItemView.of(item, plugin).model_dump(by_alias=True)
    assert shown["plugin"] == {
        "slug": "pages",
        "name": "Pages",
        "baseUrl": f"{APPS_URL}{kept.prefix}",
        "kept": True,
    }
