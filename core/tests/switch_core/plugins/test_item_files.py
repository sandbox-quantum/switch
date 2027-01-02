"""The files of an item of kind `files`, against real Postgres: a file is
started, sent and completed, on a server with an object store and on one
without; it is listed, fetched and removed; and what is left behind when an
item or a plug-in goes is cleared."""

from __future__ import annotations

import importlib.util
import time
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from switch_core.db.models import (
    Message,
    Plugin,
    PluginBlob,
    PluginItemFile,
    PluginObjectDeletion,
    PluginUpload,
    Room,
    RoomItem,
)
from switch_core.db.stores.plugin_file_store import PluginFileStore
from switch_core.messages.recorded_types import ITEM_EVENT_TYPE
from switch_core.plugins.item_files import (
    FILES_SCRIPT,
    disposition_of,
    shown_in_browser,
)
from switch_core.plugins.manifest import PluginError, item_types_of
from switch_core.plugins.object_storage import (
    InMemoryObjectStore,
    ObjectStoreSettings,
    S3ObjectStore,
    best_effort_delete_workspace_objects,
    new_object_key,
    set_active_object_store,
    tenant_prefix,
)
from switch_core.plugins.passes import PassClaims, sign_pass
from tests.conftest import TEST_KEYRING
from tests.switch_core.plugins.conftest import (
    APPS_HOST,
    APPS_URL,
    ITEM_MAX_FILES,
    OBJECT_MAX_BYTES,
    PACKAGE_MAX_BYTES,
    TENANT,
    World,
)
from tests.switch_core.plugins.packaging import zip_of

# Where an agent reaches Switch: its API address, which may be the dashboard's.
SWITCH = {"host": "switch.example.com"}
TYPES = [
    {
        "name": "folder",
        "kind": "files",
        "instructions": "List and upload with {url}/files.py.",
        "accesses": ["read", "write"],
    },
    {
        "name": "page",
        "instructions": "Publish with {url}/publish.py.",
        "accesses": ["read", "write"],
    },
]
CLIP = b"\x00\x00\x00\x18ftypmp42" + b"v" * 4000


@dataclass
class Drive:
    world: World
    plugin_id: str
    secret: str
    room: Room
    item: RoomItem
    page: RoomItem
    prefix: str

    def token(self, access: str = "write", item: RoomItem | None = None) -> str:
        item = item or self.item
        now = int(time.time())
        return sign_pass(
            self.secret,
            PassClaims(
                plugin=self.plugin_id,
                plugin_slug="drive",
                tenant=TENANT,
                room=self.room.id,
                item=item.id,
                ref=item.ref,
                type=item.type,
                access=access,
                sub=self.world.buddy.id,
                sub_kind="agent",
                iat=now,
                exp=now + 300,
            ),
        )

    def auth(self, access: str = "write") -> dict[str, str]:
        return {"authorization": f"Bearer {self.token(access)}", **SWITCH}

    async def start(self, path: str, size: int, **more: Any) -> httpx.Response:
        return await self.world.client.post(
            f"{self.prefix}/items/{self.item.ref}/uploads",
            json={"path": path, "size": size, **more},
            headers=self.auth(),
        )

    async def complete(self, upload: str) -> httpx.Response:
        return await self.world.client.post(
            f"{self.prefix}/items/{self.item.ref}/uploads/{upload}/complete",
            headers=self.auth(),
        )

    async def put(self, path: str, data: bytes, **more: Any) -> dict[str, Any]:
        """Upload `data` to `path` the way a client does, wherever the bytes
        go."""
        started = await self.start(path, len(data), **more)
        assert started.status_code == 201, started.text
        upload = started.json()
        store = self.world.item_files.object_store
        if isinstance(store, InMemoryObjectStore):
            store.objects[store.signed_uploads[-1]["key"]] = data
        else:
            sent = await self.world.client.put(
                upload["url"], content=data, headers={**upload["headers"], **SWITCH}
            )
            assert sent.status_code == 204, sent.text
        done = await self.complete(upload["upload"])
        assert done.status_code == 200, done.text
        return dict(done.json())

    async def listing(self) -> dict[str, Any]:
        listed = await self.world.client.get(
            f"{self.prefix}/items/{self.item.ref}/files", headers=self.auth("read")
        )
        assert listed.status_code == 200, listed.text
        return dict(listed.json())

    async def fetch(self, path: str, query: str = "") -> httpx.Response:
        return await self.world.client.get(
            f"{self.prefix}/file/{self.token('read')}/{path}{query}", headers=APPS_HOST
        )

    async def remove(self, path: str) -> httpx.Response:
        return await self.world.client.delete(
            f"{self.prefix}/items/{self.item.ref}/files/{path}", headers=self.auth()
        )

    async def count(self, model: Any) -> int:
        async with self.world.factory() as session:
            return int(await session.scalar(select(func.count()).select_from(model)))

    async def stored_item(self) -> RoomItem:
        async with self.world.factory() as session:
            item = await session.get(RoomItem, (TENANT, self.item.id))
            assert item is not None
            return item


async def _item(world: World, room: Room, type_: str, ref: str) -> RoomItem:
    item, _ = await world.items.create_item(
        TENANT,
        room,
        plugin_slug="drive",
        type_=type_,
        ref=ref,
        title=ref,
        summary={},
        created_by=world.alice.id,
    )
    return item


@pytest.fixture
async def drive(world: World) -> Drive:
    installed = await world.client.post(
        "/plugins",
        json={
            "slug": "drive",
            "name": "Drive",
            "items": {"store": "switch", "types": TYPES},
        },
        headers=world.as_user(world.admin),
    )
    assert installed.status_code == 201, installed.text
    plugin_id = installed.json()["plugin"]["pluginId"]
    async with world.factory() as session:
        plugin = await session.get(Plugin, (TENANT, plugin_id))
        assert plugin is not None and plugin.encrypted_secret is not None
        secret = TEST_KEYRING.decrypt(plugin.encrypted_secret)
        room = Room(
            transport_room_id="!drive:switch.test", name="drive", description=""
        )
        session.add(room)
        await session.commit()
    return Drive(
        world=world,
        plugin_id=plugin_id,
        secret=secret,
        room=room,
        item=await _item(world, room, "folder", "shared"),
        page=await _item(world, room, "page", "home"),
        prefix=f"/plugins/v1/kept/{plugin_id}",
    )


@pytest.fixture
def bucket(drive: Drive) -> InMemoryObjectStore:
    store = InMemoryObjectStore(prefix="apps")
    drive.world.item_files.object_store = store
    return store


def test_a_kind_is_for_the_types_of_a_store_switch_keeps() -> None:
    folder, page = item_types_of(TYPES, kept=True)
    assert folder.holds_files and folder.as_json()["kind"] == "files"
    assert not page.holds_files and "kind" not in page.as_json()
    with pytest.raises(PluginError, match="only the types of a store Switch keeps"):
        item_types_of(TYPES, kept=False)
    with pytest.raises(PluginError, match="a kind is one of page, files"):
        item_types_of([{**TYPES[0], "kind": "table"}], kept=True)


async def test_without_an_object_store_a_file_goes_through_switch(
    drive: Drive,
) -> None:
    started = await drive.start("clips/intro.mp4", len(CLIP), labels={"scene": "intro"})
    assert started.status_code == 201, started.text
    upload = started.json()
    assert upload["method"] == "PUT"
    assert upload["url"] == f"{drive.prefix}/uploads/{upload['upload']}"
    assert upload["headers"] == {"Content-Type": "video/mp4"}

    early = await drive.complete(upload["upload"])
    assert early.status_code == 409
    assert "have not been sent" in early.json()["detail"]
    short = await drive.world.client.put(
        upload["url"], content=CLIP[:-1], headers=SWITCH
    )
    assert short.status_code == 422
    assert (await drive.listing())["files"] == []

    sent = await drive.world.client.put(upload["url"], content=CLIP, headers=SWITCH)
    assert sent.status_code == 204
    done = await drive.complete(upload["upload"])
    assert done.status_code == 200, done.text
    assert done.json()["path"] == "clips/intro.mp4"
    assert done.json()["size"] == len(CLIP)
    assert done.json()["contentType"] == "video/mp4"
    assert done.json()["labels"] == {"scene": "intro"}

    listed = await drive.listing()
    assert listed["revision"] == 1
    assert [file["path"] for file in listed["files"]] == ["clips/intro.mp4"]
    item = await drive.stored_item()
    assert item.revision == 1
    assert item.summary == {"files": 1, "bytes": len(CLIP)}
    assert await drive.count(PluginUpload) == 0
    again = await drive.complete(upload["upload"])
    assert again.status_code == 404

    fetched = await drive.fetch("clips/intro.mp4")
    assert fetched.status_code == 200
    assert fetched.content == CLIP
    assert fetched.headers["content-type"] == "video/mp4"
    assert fetched.headers["content-disposition"].startswith("inline;")
    assert fetched.headers["x-content-type-options"] == "nosniff"


async def test_each_change_tells_the_room(drive: Drive) -> None:
    await drive.put("a.txt", b"one")
    await drive.put("a.txt", b"three")
    assert (await drive.remove("a.txt")).status_code == 204
    async with drive.world.factory() as session:
        told = await session.scalars(
            select(Message.content)
            .where(
                Message.room_id == drive.room.id, Message.event_type == ITEM_EVENT_TYPE
            )
            .order_by(Message.seq)
        )
        revisions = [
            content.get("revision")
            for content in told
            if content["item_id"] == drive.item.id
        ]
    # Placed, then put, replaced and removed.
    assert revisions == [0, 1, 2, 3]
    assert (await drive.stored_item()).summary == {"files": 0, "bytes": 0}
    assert (await drive.remove("a.txt")).status_code == 404


async def test_with_an_object_store_the_bytes_never_pass_through_switch(
    drive: Drive, bucket: InMemoryObjectStore
) -> None:
    started = await drive.start("clips/intro.mp4", len(CLIP))
    assert started.status_code == 201, started.text
    upload = started.json()
    [signed] = bucket.signed_uploads
    assert signed["size"] == len(CLIP) and signed["content_type"] == "video/mp4"
    assert signed["key"].startswith(f"apps/{TENANT}/items/{drive.item.id}/")
    assert "intro" not in signed["key"]
    assert upload["url"].startswith("https://bucket.example.com/")

    early = await drive.complete(upload["upload"])
    assert early.status_code == 409
    through = await drive.world.client.put(
        f"{drive.prefix}/uploads/{upload['upload']}", content=CLIP, headers=SWITCH
    )
    assert through.status_code == 409

    bucket.objects[signed["key"]] = CLIP
    done = await drive.complete(upload["upload"])
    assert done.status_code == 200, done.text
    assert await drive.count(PluginBlob) == 0

    fetched = await drive.fetch("clips/intro.mp4")
    assert fetched.status_code == 303
    location = fetched.headers["location"]
    assert location.startswith(f"https://bucket.example.com/{signed['key']}?signed=get")
    assert "type=video/mp4" in location and "disposition=inline" in location
    asked = await drive.fetch("clips/intro.mp4", "?download=1")
    assert "disposition=attachment" in asked.headers["location"]


async def test_an_object_of_another_size_is_refused_and_deleted(
    drive: Drive, bucket: InMemoryObjectStore
) -> None:
    upload = (await drive.start("a.bin", 10)).json()
    key = bucket.signed_uploads[-1]["key"]
    bucket.objects[key] = b"x" * 11
    done = await drive.complete(upload["upload"])
    assert done.status_code == 422
    assert "10 bytes and 11 were sent" in done.json()["detail"]
    assert key not in bucket.objects
    assert await drive.count(PluginUpload) == 0
    assert await drive.count(PluginObjectDeletion) == 0
    assert (await drive.listing())["files"] == []


async def test_replacing_or_removing_a_file_deletes_its_object(
    drive: Drive, bucket: InMemoryObjectStore
) -> None:
    await drive.put("a.bin", b"first")
    [first] = bucket.objects
    await drive.put("a.bin", b"second!")
    [second] = bucket.objects
    assert second != first
    assert bucket.objects[second] == b"second!"
    assert (await drive.remove("a.bin")).status_code == 204
    assert bucket.objects == {}
    assert await drive.count(PluginObjectDeletion) == 0


async def test_an_object_that_cannot_be_deleted_stays_queued(
    drive: Drive, bucket: InMemoryObjectStore
) -> None:
    await drive.put("a.bin", b"first")
    [key] = bucket.objects
    drive.world.item_files.object_store = None
    assert (await drive.remove("a.bin")).status_code == 204
    assert await drive.count(PluginObjectDeletion) == 1
    assert key in bucket.objects
    drive.world.item_files.object_store = bucket
    await drive.world.item_files.delete_queued_objects(TENANT)
    assert bucket.objects == {}
    assert await drive.count(PluginObjectDeletion) == 0


async def test_what_a_file_may_be(drive: Drive, bucket: InMemoryObjectStore) -> None:
    for path in ("", "/etc/passwd", "a/../b", "a//b", "a\\b", "a\nb", "x" * 301):
        refused = await drive.start(path, 1)
        assert refused.status_code == 422, path
    assert (await drive.start("a", -1)).status_code == 422
    assert (await drive.start("a", 1, contentType="not a type")).status_code == 422
    assert (await drive.start("a", 1, labels={"bad key": "x"})).status_code == 422
    assert (await drive.start("a", 1, labels={"k": "x" * 201})).status_code == 422
    too_large = await drive.start("a", OBJECT_MAX_BYTES + 1)
    assert too_large.status_code == 413
    drive.world.item_files.object_store = None
    in_database = await drive.start("a", PACKAGE_MAX_BYTES + 1)
    assert in_database.status_code == 413
    assert "keeps files in its database" in in_database.json()["detail"]
    assert await drive.count(PluginUpload) == 0


async def test_an_item_holds_only_so_many_files(drive: Drive) -> None:
    for number in range(ITEM_MAX_FILES):
        await drive.put(f"{number}.txt", b"x")
    full = await drive.start("one-more.txt", 1)
    assert full.status_code == 422
    assert "the most one item holds" in full.json()["detail"]
    # Replacing one of them adds none.
    await drive.put("0.txt", b"yy")


async def test_a_pass_is_for_its_item_its_access_and_its_kind(drive: Drive) -> None:
    await drive.put("a.txt", b"x")
    client = drive.world.client
    files = f"{drive.prefix}/items/{drive.item.ref}/files"
    assert (await client.get(files, headers=SWITCH)).status_code == 401
    reading = {"authorization": f"Bearer {drive.token('read')}", **SWITCH}
    started = await client.post(
        f"{drive.prefix}/items/{drive.item.ref}/uploads",
        json={"path": "b", "size": 1},
        headers=reading,
    )
    assert started.status_code == 403
    assert (await client.delete(f"{files}/a.txt", headers=reading)).status_code == 403
    other = await client.get(
        f"{drive.prefix}/items/{drive.page.ref}/files", headers=reading
    )
    assert other.status_code == 403

    # A page item takes no files, and a files item no page.
    page_pass = {
        "authorization": f"Bearer {drive.token('write', drive.page)}",
        **SWITCH,
    }
    as_files = await client.get(
        f"{drive.prefix}/items/{drive.page.ref}/files", headers=page_pass
    )
    assert as_files.status_code == 409
    assert "holds a page" in as_files.json()["detail"]
    as_page = await client.post(
        f"{drive.prefix}/items/{drive.item.ref}/versions",
        content=zip_of({"index.html": b"<p>hi"}),
        headers={**drive.auth(), "content-type": "application/zip"},
    )
    assert as_page.status_code == 409
    assert "holds files" in as_page.json()["detail"]
    viewed = await client.get(
        f"{drive.prefix}/view/{drive.token('read')}", headers=APPS_HOST
    )
    assert viewed.status_code == 409


async def test_a_file_is_never_served_as_a_page(drive: Drive) -> None:
    await drive.put("evil.html", b"<script>alert(1)</script>")
    await drive.put("drawing.svg", b"<svg onload=alert(1)>")
    for path in ("evil.html", "drawing.svg"):
        fetched = await drive.fetch(path)
        assert fetched.status_code == 200
        assert fetched.headers["content-type"] == "application/octet-stream"
        assert fetched.headers["content-disposition"].startswith("attachment;")
        assert "sandbox" in fetched.headers["content-security-policy"]
    assert shown_in_browser("image/png") and shown_in_browser("video/mp4")
    assert shown_in_browser("text/plain; charset=utf-8")
    assert not shown_in_browser("text/html") and not shown_in_browser("image/svg+xml")
    assert disposition_of('a/né "x".png', "image/png", download=False) == (
        "inline; filename=\"n_x_.png\"; filename*=UTF-8''n%C3%A9%20%22x%22.png"
    )


async def test_an_items_files_go_with_it(
    drive: Drive, bucket: InMemoryObjectStore
) -> None:
    await drive.put("a.bin", b"in the bucket")
    await drive.start("pending.bin", 5)
    drive.world.item_files.object_store = None
    await drive.put("b.txt", b"in the database")
    drive.world.item_files.object_store = bucket
    assert await drive.count(PluginBlob) == 1

    await drive.world.items.delete_item(TENANT, drive.room, drive.item.id)
    await drive.world.item_files.delete_queued_objects(TENANT)
    assert await drive.count(PluginItemFile) == 0
    assert await drive.count(PluginUpload) == 0
    assert await drive.count(PluginBlob) == 0
    assert bucket.objects == {}
    assert await drive.count(PluginObjectDeletion) == 0


async def test_removing_the_plugin_removes_its_items_files(
    drive: Drive, bucket: InMemoryObjectStore
) -> None:
    await drive.put("a.bin", b"in the bucket")
    removed = await drive.world.client.delete(
        "/plugins/drive", headers=drive.world.as_user(drive.world.admin)
    )
    assert removed.status_code == 204, removed.text
    assert await drive.count(PluginItemFile) == 0
    assert bucket.objects == {}


async def test_a_sweep_clears_lapsed_uploads_and_items_that_went_with_their_room(
    drive: Drive, bucket: InMemoryObjectStore
) -> None:
    await drive.put("a.bin", b"kept")
    await drive.start("never-sent.bin", 5)
    lapsed = bucket.signed_uploads[-1]["key"]
    bucket.objects[lapsed] = b"12345"
    async with drive.world.factory() as session:
        upload = (await session.scalars(select(PluginUpload))).one()
        upload.expires_at = upload.created_at
        await session.commit()
    async with drive.world.factory() as session:
        await PluginFileStore().sweep(session)
        await session.commit()
    await drive.world.item_files.delete_queued_objects(TENANT)
    assert await drive.count(PluginUpload) == 0
    assert lapsed not in bucket.objects and len(bucket.objects) == 1

    # The database deletes a room's items itself, leaving their files.
    async with drive.world.factory() as session:
        await session.delete(await session.get(Room, drive.room.id))
        await session.commit()
    assert await drive.count(PluginItemFile) == 1
    async with drive.world.factory() as session:
        await PluginFileStore().sweep(session)
        await session.commit()
    await drive.world.item_files.delete_queued_objects(TENANT)
    assert await drive.count(PluginItemFile) == 0
    assert bucket.objects == {}


async def test_a_deleted_workspaces_objects_are_deleted() -> None:
    store = InMemoryObjectStore(prefix="apps")
    other = "11111111-1111-1111-1111-111111111111"
    mine = new_object_key("apps", TENANT, "a" * 32)
    theirs = new_object_key("apps", other, "b" * 32)
    store.objects = {mine: b"1", theirs: b"2"}
    set_active_object_store(store)
    try:
        await best_effort_delete_workspace_objects(TENANT)
    finally:
        set_active_object_store(None)
    assert list(store.objects) == [theirs]
    assert tenant_prefix("", TENANT) == f"{TENANT}/items/"
    with pytest.raises(ValueError):
        tenant_prefix("apps", "../other")


def test_object_store_settings_are_checked() -> None:
    def settings(**values: Any) -> ObjectStoreSettings:
        base: dict[str, Any] = {
            "bucket": "apps-bucket",
            "prefix": "",
            "region": None,
            "endpoint_url": None,
            "allow_insecure_endpoint": False,
            "addressing_style": "auto",
            "kms_key_id": None,
        }
        return ObjectStoreSettings(**{**base, **values})

    settings().validate()
    settings(bucket=None, prefix="//bad").validate()
    settings(endpoint_url="http://localhost:9000").validate()
    for bad in (
        {"bucket": "Not_A_Bucket"},
        {"prefix": "/lead"},
        {"prefix": "a/../b"},
        {"endpoint_url": "ftp://x"},
        {"endpoint_url": "http://minio.internal:9000"},
    ):
        with pytest.raises(ValueError):
            settings(**bad).validate()


async def test_a_signed_link_holds_the_size_the_type_and_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-access-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret-key")
    store = S3ObjectStore(
        ObjectStoreSettings(
            bucket="apps-bucket",
            prefix="apps",
            region="eu-west-1",
            endpoint_url=None,
            allow_insecure_endpoint=False,
            addressing_style="virtual",
            kms_key_id="key-1",
        )
    )
    try:
        key = new_object_key("apps", TENANT, "a" * 32)
        upload = await store.sign_upload(
            key, size=1234, content_type="video/mp4", seconds=600
        )
        download = await store.sign_download(
            key,
            content_type="video/mp4",
            disposition='inline; filename="a.mp4"',
            seconds=600,
        )
    finally:
        store.close()
    put = httpx.URL(upload.url)
    assert put.host == "apps-bucket.s3.eu-west-1.amazonaws.com"
    assert put.path == f"/{key}"
    assert put.params["X-Amz-Algorithm"] == "AWS4-HMAC-SHA256"
    assert put.params["X-Amz-Expires"] == "600"
    signed = put.params["X-Amz-SignedHeaders"].split(";")
    assert {"content-length", "content-type", "host"} <= set(signed)
    assert "x-amz-server-side-encryption" in signed
    assert upload.headers == {
        "Content-Type": "video/mp4",
        "x-amz-server-side-encryption": "aws:kms",
        "x-amz-server-side-encryption-aws-kms-key-id": "key-1",
    }
    get = httpx.URL(download)
    assert get.params["response-content-type"] == "video/mp4"
    assert get.params["response-content-disposition"] == 'inline; filename="a.mp4"'


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("item_files_cli", FILES_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_files_script_is_served_open_and_as_shipped(drive: Drive) -> None:
    served = await drive.world.client.get(f"{drive.prefix}/files.py", headers=SWITCH)
    assert served.status_code == 200
    assert served.content == FILES_SCRIPT.read_bytes()
    script = _script()
    assert script.claims_of(drive.token())["ref"] == drive.item.ref
    assert script.labels_of(["preview_of=clips/intro.mp4"]) == {
        "preview_of": "clips/intro.mp4"
    }
    assert script.over_tls_or_local("http://localhost:8000/x")
    assert not script.over_tls_or_local("http://switch.example.com/x")


EXAMPLE = Path(__file__).resolve().parents[4] / "examples" / "plugins" / "shared-files"


async def test_the_example_app_is_a_package_whose_folders_take_files(
    world: World,
) -> None:
    """`examples/plugins/shared-files` as shipped: uploaded, made live, a
    folder started with its action, and a file put in it with the pass the
    gateway gives someone in the room."""
    admin = world.as_user(world.admin)
    package = zip_of(
        {
            "plugin.json": (EXAMPLE / "plugin.json").read_bytes(),
            "ui/index.html": (EXAMPLE / "ui" / "index.html").read_bytes(),
        }
    )
    uploaded = await world.client.post(
        "/plugins/packages",
        files={"package": ("shared-files.zip", package, "application/zip")},
        headers=admin,
    )
    assert uploaded.status_code == 201, uploaded.text
    live = await world.client.post(
        "/plugins/shared-files/versions/1/live", headers=admin
    )
    assert live.status_code == 200, live.text

    started = await world.client.post(
        "/plugins/shared-files/actions/new-folder",
        json={"params": {"name": "Launch clips"}},
        headers=admin,
    )
    assert started.status_code == 201, started.text
    [room] = started.json()["rooms"]
    assert room["roomKind"] == "shared-files"
    listed = await world.client.get(f"/chats/{room['roomId']}/items", headers=admin)
    assert listed.status_code == 200, listed.text
    [item] = listed.json()["items"]
    assert (item["type"], item["title"]) == ("folder", "Launch clips")

    granted = await world.client.post(
        f"/chats/{room['roomId']}/items/{item['itemId']}/pass",
        json={"access": "write"},
        headers=admin,
    )
    assert granted.status_code == 200, granted.text
    store = granted.json()["url"]
    assert store.startswith(f"{APPS_URL}/plugins/v1/kept/")
    bearer = {"authorization": f"Bearer {granted.json()['pass']}", **APPS_HOST}
    begun = await world.client.post(
        f"{store}/items/{item['ref']}/uploads",
        json={"path": "intro.mp4", "size": len(CLIP)},
        headers=bearer,
    )
    assert begun.status_code == 201, begun.text
    sent = await world.client.put(
        begun.json()["url"],
        content=CLIP,
        headers={**begun.json()["headers"], **APPS_HOST},
    )
    assert sent.status_code == 204, sent.text
    done = await world.client.post(
        f"{store}/items/{item['ref']}/uploads/{begun.json()['upload']}/complete",
        headers=bearer,
    )
    assert done.status_code == 200, done.text
    files = await world.client.get(f"{store}/items/{item['ref']}/files", headers=bearer)
    assert [file["path"] for file in files.json()["files"]] == ["intro.mp4"]
