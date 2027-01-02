"""Direct room-item file operations (`list_item_files`, `read_item_file`,
`write_item_files`, `delete_item_file`) against real Postgres, through the
agent operation front door alongside the kept-store HTTP routes.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import secrets
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.apps.item_files import (
    FileLimits,
    ItemFiles,
    create_item_files_router,
)
from switch_core.apps.item_tools import (
    ITEM_TOOL_MAX_FILE_BYTES,
    ITEM_TOOL_MAX_TOTAL_BYTES,
)
from switch_core.apps.items import RoomItems
from switch_core.apps.kept_store import PUBLISH_SCRIPT, create_kept_store_router
from switch_core.apps.manifest import AppError
from switch_core.apps.object_storage import InMemoryObjectStore
from switch_core.apps.packages import AppPackages
from switch_core.apps.service import Apps
from switch_core.apps.urls import installed_app_urls
from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.operations.definitions import APP_OPERATIONS
from switch_core.bridges.agent.operations.registry import (
    disable_operation_group,
    enable_operation_group,
)
from switch_core.db.models import (
    Agent,
    ApiKey,
    Client,
    Message,
    Room,
    RoomItem,
    User,
    room_agents,
)
from switch_core.gateway.apps import app_error_response
from switch_core.gateway.apps import router as apps_router
from switch_core.messages.recorded_types import ITEM_EVENT_TYPE
from tests.routing import router_on
from tests.switch_core.apps.packaging import zip_of
from tests.switch_core.management.harness import (
    Harness,
    add_admin,
    bearer,
    build_harness,
    cookies_for,
)

APPS_URL = "https://apps.example.com"
SWITCH_HOST = {"host": "switch.example.com"}
APPS_HOST = {"host": "apps.example.com"}
ITEM_MAX_FILES = 4
THROUGH_SWITCH_MAX_BYTES = 512 * 1024

KEPT_MANIFEST = {
    "slug": "workspace-items",
    "name": "Workspace items",
    "items": {
        "store": "switch",
        "types": [
            {
                "name": "page",
                "instructions": "Use item tools for small edits or publish.py for builds.",
                "accesses": ["read", "write"],
            },
            {
                "name": "folder",
                "kind": "files",
                "instructions": "Use item tools for text files or files.py for large/binary files.",
                "accesses": ["read", "write"],
            },
        ],
    },
}

OUTSIDE_MANIFEST = {
    "slug": "external-store",
    "name": "External store",
    "items": {
        "baseUrl": "http://127.0.0.1:8100",
        "types": [
            {
                "name": "design",
                "instructions": "Talk to the outside store with get_item_pass.",
                "accesses": ["read", "write"],
            }
        ],
    },
}


@dataclass
class Fixture:
    harness: Harness
    client: httpx.AsyncClient
    item_files: ItemFiles
    admin: User
    room_id: str
    agent_id: str
    as_agent: dict[str, str]
    outsider_id: str
    as_outsider: dict[str, str]
    kept_app_id: str
    page_item_id: str
    page_ref: str
    files_item_id: str
    files_ref: str
    outside_item_id: str

    async def op(
        self,
        operation: str,
        body: dict[str, Any],
        *,
        outsider: bool = False,
    ) -> httpx.Response:
        agent_id = self.outsider_id if outsider else self.agent_id
        headers = self.as_outsider if outsider else self.as_agent
        return await self.client.post(
            f"/agents/{agent_id}/ops/{operation}",
            json=body,
            headers=headers,
        )

    async def item_events(self) -> int:
        async with self.harness.session_factory() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(
                    Message.room_id == self.room_id,
                    Message.event_type == ITEM_EVENT_TYPE,
                )
            )
            return int(count or 0)


async def _add_agent(
    harness: Harness, owner: User, name: str, room_id: str | None
) -> tuple[str, dict[str, str]]:
    raw_key = f"sw_{secrets.token_hex(16)}"
    async with harness.session_factory() as session:
        client_row = Client(
            type="agent",
            transport_user_id=f"@{name}:switch.test",
            display_name=name,
        )
        session.add(client_row)
        await session.flush()
        api_key = ApiKey(
            type="agent",
            key_hash=hashlib.sha256(raw_key.encode()).hexdigest(),
            encrypted_key=f"enc-{name}",
            label=f"{name} key",
            user_id=owner.id,
        )
        session.add(api_key)
        await session.flush()
        agent = Agent(
            name=name,
            description="",
            connector_type="external",
            integration_profile={"connection_model": "session_passive"},
            client_id=client_row.id,
            api_key_id=api_key.id,
            agent_type="always_on",
            owner_id=owner.id,
        )
        session.add(agent)
        await session.flush()
        if room_id is not None:
            await session.execute(
                insert(room_agents).values(room_id=room_id, agent_id=agent.id)
            )
        await session.commit()
        return agent.id, bearer(raw_key)


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Harness]:
    harness = build_harness(session_factory)
    items = RoomItems(
        session_factory=session_factory,
        router=router_on(session_factory),
        keyring=harness.protocol.config.keyring,
        apps_url=APPS_URL,
    )
    item_files = ItemFiles(
        room_items=items,
        session_factory=session_factory,
        object_store=None,
        limits=FileLimits(
            through_switch_max_bytes=THROUGH_SWITCH_MAX_BYTES,
            object_max_bytes=8 * 1024 * 1024,
            item_max_files=ITEM_MAX_FILES,
        ),
    )
    apps = Apps(
        session_factory=session_factory,
        keyring=harness.protocol.config.keyring,
        urls=installed_app_urls(session_factory, enabled=True, apps_url=APPS_URL),
        apps_url=APPS_URL,
    )
    harness.gateway_app.state.room_items = items
    harness.gateway_app.state.item_files = item_files
    harness.gateway_app.state.apps = apps
    harness.gateway_app.state.app_packages = AppPackages(
        apps=apps,
        keyring=harness.protocol.config.keyring,
        apps_url=APPS_URL,
        max_bytes=THROUGH_SWITCH_MAX_BYTES,
    )
    harness.protocol.room_items = items
    harness.protocol.item_files = item_files
    harness.protocol.apps = apps
    harness.gateway_app.add_exception_handler(AppError, app_error_response)
    harness.gateway_app.include_router(apps_router, prefix="/apps")
    harness.app.include_router(
        create_kept_store_router(
            items,
            session_factory,
            apps_url=APPS_URL,
            max_bytes=THROUGH_SWITCH_MAX_BYTES,
        )
    )
    harness.app.include_router(
        create_item_files_router(item_files, items, apps_url=APPS_URL)
    )
    previous = op_context._protocol
    op_context.init_operations_protocol(harness.protocol)
    enable_operation_group(APP_OPERATIONS)
    try:
        yield harness
    finally:
        disable_operation_group(APP_OPERATIONS)
        op_context._protocol = previous


@pytest.fixture
async def env(harness: Harness) -> AsyncIterator[Fixture]:
    async with harness.client() as client:
        admin = await add_admin(harness.session_factory, "ada")
        kept_resp = await client.post(
            "/gateway/apps", json=KEPT_MANIFEST, cookies=cookies_for(admin)
        )
        assert kept_resp.status_code == 201, kept_resp.text
        kept_app_id = kept_resp.json()["app"]["appId"]

        outside_resp = await client.post(
            "/gateway/apps", json=OUTSIDE_MANIFEST, cookies=cookies_for(admin)
        )
        assert outside_resp.status_code == 201, outside_resp.text
        outside_app_id = outside_resp.json()["app"]["appId"]

        async with harness.session_factory() as session:
            session.add(
                Client(
                    type="admin",
                    transport_user_id="@switch-admin:switch.test",
                    display_name="admin",
                )
            )
            room = Room(
                transport_room_id="!items-tools:switch.test",
                name="items-tools",
                description="",
            )
            session.add(room)
            await session.flush()
            page_item = RoomItem(
                room_id=room.id,
                app_id=kept_app_id,
                type="page",
                ref="welcome-state",
                title="Welcome State",
                summary={},
                revision=0,
            )
            files_item = RoomItem(
                room_id=room.id,
                app_id=kept_app_id,
                type="folder",
                ref="shared-folder",
                title="Shared Folder",
                summary={},
                revision=0,
            )
            outside_item = RoomItem(
                room_id=room.id,
                app_id=outside_app_id,
                type="design",
                ref="ext-1",
                title="External Design",
                summary={},
                revision=0,
            )
            session.add_all([page_item, files_item, outside_item])
            await session.commit()
            room_id = room.id
            page_item_id, page_ref = page_item.id, page_item.ref
            files_item_id, files_ref = files_item.id, files_item.ref
            outside_item_id = outside_item.id

        agent_id, as_agent = await _add_agent(harness, admin, "buddy", room_id)
        outsider_id, as_outsider = await _add_agent(harness, admin, "outsider", None)

        yield Fixture(
            harness=harness,
            client=client,
            item_files=harness.gateway_app.state.item_files,
            admin=admin,
            room_id=room_id,
            agent_id=agent_id,
            as_agent=as_agent,
            outsider_id=outsider_id,
            as_outsider=as_outsider,
            kept_app_id=kept_app_id,
            page_item_id=page_item_id,
            page_ref=page_ref,
            files_item_id=files_item_id,
            files_ref=files_ref,
            outside_item_id=outside_item_id,
        )


# ── Page items ───────────────────────────────────────────────────────────────


async def test_page_item_write_patch_read_delete_and_http_interop(
    env: Fixture,
) -> None:
    empty = await env.op("list_item_files", {"item_id": env.page_item_id})
    assert empty.status_code == 200, empty.text
    assert empty.json()["result"] == {
        "item_id": env.page_item_id,
        "kind": "page",
        "revision": 0,
        "version": 0,
        "files": [],
    }

    missing_read = await env.op(
        "read_item_file", {"item_id": env.page_item_id, "path": "state.json"}
    )
    assert missing_read.status_code == 400
    assert "Nothing is published yet" in missing_read.text

    no_index = await env.op(
        "write_item_files",
        {"item_id": env.page_item_id, "files": {"state.json": '{"step": 1}'}},
    )
    assert no_index.status_code == 400
    assert "index.html" in no_index.text

    v1 = await env.op(
        "write_item_files",
        {
            "item_id": env.page_item_id,
            "files": {
                "index.html": "<!doctype html><title>State</title>",
                "state.json": '{"step": 1}',
                "notes.txt": "initial",
            },
        },
    )
    assert v1.status_code == 200, v1.text
    assert v1.json()["result"]["version"] == 1
    assert v1.json()["result"]["revision"] == 1
    assert v1.json()["result"]["files"] == 3
    assert v1.json()["result"]["written"] == ["index.html", "notes.txt", "state.json"]
    assert await env.item_events() == 1

    # Patch only state.json: index.html and notes.txt stay untouched.
    v2 = await env.op(
        "write_item_files",
        {
            "item_id": env.page_item_id,
            "files": {"state.json": '{"step": 2}'},
        },
    )
    assert v2.status_code == 200, v2.text
    assert v2.json()["result"]["version"] == 2
    assert v2.json()["result"]["files"] == 3
    assert await env.item_events() == 2

    read_v2 = await env.op(
        "read_item_file", {"item_id": env.page_item_id, "path": "state.json"}
    )
    assert read_v2.status_code == 200, read_v2.text
    assert read_v2.json()["result"]["content"] == '{"step": 2}'
    assert read_v2.json()["result"]["version"] == 2

    # Previous version remains readable by explicit version number.
    read_v1 = await env.op(
        "read_item_file",
        {"item_id": env.page_item_id, "path": "state.json", "version": 1},
    )
    assert read_v1.status_code == 200, read_v1.text
    assert read_v1.json()["result"]["content"] == '{"step": 1}'
    assert read_v1.json()["result"]["version"] == 1

    # HTTP kept store serves what the MCP tool wrote.
    read_pass = (
        await env.op("get_item_pass", {"item_id": env.page_item_id, "access": "read"})
    ).json()["result"]["pass"]
    view = await env.client.get(
        f"/apps/v1/kept/{env.kept_app_id}/view/{read_pass}/state.json",
        headers=APPS_HOST,
    )
    assert view.status_code == 303
    served = await env.client.get(view.headers["location"], headers=APPS_HOST)
    assert served.status_code == 200
    assert served.text == '{"step": 2}'

    # Delete a non-index file; index.html itself cannot be deleted.
    cannot_delete_index = await env.op(
        "delete_item_file", {"item_id": env.page_item_id, "path": "index.html"}
    )
    assert cannot_delete_index.status_code == 400
    assert "Cannot delete index.html" in cannot_delete_index.text

    deleted = await env.op(
        "delete_item_file", {"item_id": env.page_item_id, "path": "notes.txt"}
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["result"]["version"] == 3
    assert deleted.json()["result"]["files"] == 2

    listed = await env.op("list_item_files", {"item_id": env.page_item_id})
    assert [f["path"] for f in listed.json()["result"]["files"]] == [
        "index.html",
        "state.json",
    ]

    # HTTP upload is immediately readable via MCP tools.
    write_pass = (
        await env.op("get_item_pass", {"item_id": env.page_item_id, "access": "write"})
    ).json()["result"]["pass"]
    http_pub = await env.client.post(
        f"/apps/v1/kept/{env.kept_app_id}/items/{env.page_ref}/versions",
        content=zip_of({"index.html": b"<p>http</p>", "state.json": b'{"step": 9}'}),
        headers={"authorization": f"Bearer {write_pass}", **SWITCH_HOST},
    )
    assert http_pub.status_code == 201, http_pub.text

    read_after_http = await env.op(
        "read_item_file", {"item_id": env.page_item_id, "path": "state.json"}
    )
    assert read_after_http.json()["result"]["content"] == '{"step": 9}'
    assert read_after_http.json()["result"]["version"] == 4


async def test_page_item_rejects_labels_and_content_types(env: Fixture) -> None:
    bad_labels = await env.op(
        "write_item_files",
        {
            "item_id": env.page_item_id,
            "files": {"index.html": "<p>x</p>"},
            "labels": {"index.html": {"role": "main"}},
        },
    )
    assert bad_labels.status_code == 400
    assert "only supported on items of kind 'files'" in bad_labels.text

    bad_types = await env.op(
        "write_item_files",
        {
            "item_id": env.page_item_id,
            "files": {"index.html": "<p>x</p>"},
            "content_types": {"index.html": "text/html"},
        },
    )
    assert bad_types.status_code == 400
    assert "only supported on items of kind 'files'" in bad_types.text


# ── Files items (DB-backed and ObjectStore-backed) ───────────────────────────


@pytest.mark.parametrize("use_bucket", [False, True])
async def test_files_item_lifecycle_and_http_interop(
    env: Fixture, use_bucket: bool
) -> None:
    store: InMemoryObjectStore | None = None
    if use_bucket:
        store = InMemoryObjectStore(prefix="apps")
        env.item_files.object_store = store

    written = await env.op(
        "write_item_files",
        {
            "item_id": env.files_item_id,
            "files": {
                "data/state.json": '{"ok": true}',
                "README.md": "# Notes\n",
            },
            "labels": {"data/state.json": {"kind": "state"}},
            "content_types": {"README.md": "text/plain"},
        },
    )
    assert written.status_code == 200, written.text
    result = written.json()["result"]
    assert result["kind"] == "files"
    assert result["revision"] == 1
    assert result["files"] == 2
    assert result["written"] == ["README.md", "data/state.json"]
    if store is not None:
        assert len(store.objects) == 2

    listed = await env.op("list_item_files", {"item_id": env.files_item_id})
    assert listed.status_code == 200, listed.text
    entries = {f["path"]: f for f in listed.json()["result"]["files"]}
    assert entries["data/state.json"]["labels"] == {"kind": "state"}
    assert entries["README.md"]["content_type"] == "text/plain"

    read = await env.op(
        "read_item_file", {"item_id": env.files_item_id, "path": "data/state.json"}
    )
    assert read.status_code == 200, read.text
    assert read.json()["result"]["content"] == '{"ok": true}'
    assert read.json()["result"]["labels"] == {"kind": "state"}

    # HTTP listing sees the exact same files.
    read_pass = (
        await env.op("get_item_pass", {"item_id": env.files_item_id, "access": "read"})
    ).json()["result"]["pass"]
    http_listed = await env.client.get(
        f"/apps/v1/kept/{env.kept_app_id}/items/{env.files_ref}/files",
        headers={"authorization": f"Bearer {read_pass}", **SWITCH_HOST},
    )
    assert http_listed.status_code == 200, http_listed.text
    assert [f["path"] for f in http_listed.json()["files"]] == [
        "README.md",
        "data/state.json",
    ]

    # Overwrite one file + delete another in one atomic call.
    updated = await env.op(
        "write_item_files",
        {
            "item_id": env.files_item_id,
            "files": {"data/state.json": '{"ok": false}'},
            "delete": ["README.md"],
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["result"]["revision"] == 2
    assert updated.json()["result"]["files"] == 1
    assert updated.json()["result"]["deleted"] == ["README.md"]
    if store is not None:
        # Both old objects (README.md and replaced state.json) were cleaned up.
        assert len(store.objects) == 1

    # replace=True swaps the entire file set.
    replaced = await env.op(
        "write_item_files",
        {
            "item_id": env.files_item_id,
            "files": {"fresh.txt": "clean slate"},
            "replace": True,
        },
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["result"]["deleted"] == ["data/state.json"]
    if store is not None:
        assert len(store.objects) == 1

    # delete_item_file removes the last file.
    deleted = await env.op(
        "delete_item_file", {"item_id": env.files_item_id, "path": "fresh.txt"}
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["result"]["files"] == 0
    if store is not None:
        assert len(store.objects) == 0

    # Files items reject explicit version numbers.
    bad_ver = await env.op(
        "list_item_files", {"item_id": env.files_item_id, "version": 1}
    )
    assert bad_ver.status_code == 400
    assert "keeps no version history" in bad_ver.text


# ── Access control, frozen rooms, outside stores, and limits ─────────────────


async def test_outsider_is_refused_on_all_four_item_tools(env: Fixture) -> None:
    calls = [
        ("list_item_files", {"item_id": env.page_item_id}),
        ("read_item_file", {"item_id": env.page_item_id, "path": "index.html"}),
        (
            "write_item_files",
            {"item_id": env.page_item_id, "files": {"index.html": "<p>no</p>"}},
        ),
        ("delete_item_file", {"item_id": env.page_item_id, "path": "index.html"}),
    ]
    for op_name, args in calls:
        response = await env.op(op_name, args, outsider=True)
        assert response.status_code == 403, f"{op_name}: {response.text}"


async def test_outside_store_items_are_refused_and_point_to_get_item_pass(
    env: Fixture,
) -> None:
    for op_name, args in [
        ("list_item_files", {"item_id": env.outside_item_id}),
        ("read_item_file", {"item_id": env.outside_item_id, "path": "a.json"}),
        (
            "write_item_files",
            {"item_id": env.outside_item_id, "files": {"a.json": "{}"}},
        ),
        ("delete_item_file", {"item_id": env.outside_item_id, "path": "a.json"}),
    ]:
        response = await env.op(op_name, args)
        assert response.status_code == 400, f"{op_name}: {response.text}"
        assert "get_item_pass" in response.text


async def test_frozen_room_refuses_writes_and_cleans_up_s3_uploads(
    env: Fixture,
) -> None:
    store = InMemoryObjectStore(prefix="apps")
    env.item_files.object_store = store

    seeded = await env.op(
        "write_item_files",
        {"item_id": env.files_item_id, "files": {"ok.txt": "before freeze"}},
    )
    assert seeded.status_code == 200, seeded.text
    assert len(store.objects) == 1
    original_key = next(iter(store.objects))

    async with env.harness.session_factory() as session:
        room = await session.get(Room, env.room_id)
        assert room is not None
        room.frozen_at = datetime.now(UTC)
        await session.commit()

    # Reads still succeed on a frozen room.
    readable = await env.op(
        "read_item_file", {"item_id": env.files_item_id, "path": "ok.txt"}
    )
    assert readable.status_code == 200, readable.text

    # Writes are refused and leave no orphaned S3 objects behind.
    refused_write = await env.op(
        "write_item_files",
        {"item_id": env.files_item_id, "files": {"new.txt": "should fail"}},
    )
    assert refused_write.status_code == 400
    assert list(store.objects) == [original_key]

    refused_delete = await env.op(
        "delete_item_file", {"item_id": env.files_item_id, "path": "ok.txt"}
    )
    assert refused_delete.status_code == 400
    assert list(store.objects) == [original_key]


async def test_binary_and_oversized_files_are_refused_with_http_guidance(
    env: Fixture,
) -> None:
    write_pass = (
        await env.op("get_item_pass", {"item_id": env.page_item_id, "access": "write"})
    ).json()["result"]["pass"]
    big_text = ("x" * (ITEM_TOOL_MAX_FILE_BYTES + 1)).encode("utf-8")
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    http_pub = await env.client.post(
        f"/apps/v1/kept/{env.kept_app_id}/items/{env.page_ref}/versions",
        content=zip_of(
            {"index.html": b"<p>hi</p>", "big.txt": big_text, "pic.png": png_bytes}
        ),
        headers={"authorization": f"Bearer {write_pass}", **SWITCH_HOST},
    )
    assert http_pub.status_code == 201, http_pub.text

    listed = await env.op("list_item_files", {"item_id": env.page_item_id})
    assert listed.status_code == 200
    assert [f["path"] for f in listed.json()["result"]["files"]] == [
        "big.txt",
        "index.html",
        "pic.png",
    ]

    too_big_read = await env.op(
        "read_item_file", {"item_id": env.page_item_id, "path": "big.txt"}
    )
    assert too_big_read.status_code == 400
    assert "get_item_pass" in too_big_read.text

    binary_read = await env.op(
        "read_item_file", {"item_id": env.page_item_id, "path": "pic.png"}
    )
    assert binary_read.status_code == 400
    assert "get_item_pass" in binary_read.text

    too_big_write = await env.op(
        "write_item_files",
        {
            "item_id": env.files_item_id,
            "files": {"big.txt": "a" * (ITEM_TOOL_MAX_FILE_BYTES + 1)},
        },
    )
    assert too_big_write.status_code == 400
    assert "get_item_pass" in too_big_write.text

    chunk = "a" * (ITEM_TOOL_MAX_FILE_BYTES - 10)
    count = (ITEM_TOOL_MAX_TOTAL_BYTES // len(chunk)) + 1
    too_large_total = await env.op(
        "write_item_files",
        {
            "item_id": env.files_item_id,
            "files": {f"f{i}.txt": chunk for i in range(count)},
        },
    )
    assert too_large_total.status_code == 400
    assert "get_item_pass" in too_large_total.text


async def test_path_traversal_and_item_max_files_are_refused(env: Fixture) -> None:
    bad_path = await env.op(
        "write_item_files",
        {"item_id": env.files_item_id, "files": {"../escape.txt": "nope"}},
    )
    assert bad_path.status_code == 400

    store = InMemoryObjectStore(prefix="apps")
    env.item_files.object_store = store
    too_many = await env.op(
        "write_item_files",
        {
            "item_id": env.files_item_id,
            "files": {f"file-{i}.txt": "x" for i in range(ITEM_MAX_FILES + 1)},
        },
    )
    assert too_many.status_code == 400
    assert f"{ITEM_MAX_FILES}" in too_many.text
    assert len(store.objects) == 0


# ── publish.py --pass-file reuse ─────────────────────────────────────────────


def _load_publish_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("kept_publish_script", PUBLISH_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_publish_script_keeps_explicit_pass_file_for_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _load_publish_script()
    folder = tmp_path / "dist"
    folder.mkdir()
    (folder / "index.html").write_text("<p>hi</p>")
    pass_file = tmp_path / "write.pass"
    # Minimal v1 pass shape with access=write and ref=home.
    payload = "eyJhY2Nlc3MiOiJ3cml0ZSIsInJlZiI6ImhvbWUifQ"
    pass_file.write_text(f"v1.{payload}.sig")

    class FakeResponse:
        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps({"version": 1, "files": 1, "bytes": 9}).encode()

    captured: list[str] = []

    def fake_urlopen(request: Any, timeout: int = 60) -> FakeResponse:
        captured.append(request.full_url)
        return FakeResponse()

    monkeypatch.setattr(script.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        "sys.argv",
        [
            "publish.py",
            "--url",
            "https://switch.example.com/apps/v1/kept/p1",
            "--pass-file",
            str(pass_file),
            str(folder),
        ],
    )
    script.main()
    assert captured == [
        "https://switch.example.com/apps/v1/kept/p1/items/home/versions"
    ]
    # Explicit --pass-file is kept so the agent can reuse it across edits.
    assert pass_file.is_file()

    # Without --pass-file, <folder>/.publish-pass is still consumed & deleted.
    in_folder = folder / ".publish-pass"
    in_folder.write_text(f"v1.{payload}.sig")
    monkeypatch.setattr(
        "sys.argv",
        [
            "publish.py",
            "--url",
            "https://switch.example.com/apps/v1/kept/p1",
            str(folder),
        ],
    )
    script.main()
    assert not in_folder.exists()
