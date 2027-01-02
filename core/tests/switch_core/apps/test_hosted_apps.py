"""Apps whose screens Switch hosts, against real Postgres: a package is
uploaded in versions, one is made live and served on the apps address and
nowhere else, and the manifest says so either way."""

from __future__ import annotations

import json
import time
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.apps.actions import check_manifest
from switch_core.apps.apps_address import kept_url
from switch_core.apps.bundle import KEPT_STORE, manifest_of
from switch_core.apps.hosted import Viewer, create_hosted_router
from switch_core.apps.manifest import AppError
from switch_core.apps.packages import AppPackages, Publisher
from switch_core.apps.preview_tickets import (
    PREVIEW_TICKET_SECONDS,
    TICKET_COOKIE,
    PreviewClaims,
    sign_preview_ticket,
    ticket_opens,
)
from switch_core.apps.service import Apps
from switch_core.apps.urls import installed_app_urls
from switch_core.db.models import App, AppBlob, AppFile, AppVersion
from switch_core.gateway.origin_check import REFUSAL, OriginCheckMiddleware
from switch_core.keys import Keyring
from tests.conftest import TEST_KEYRING
from tests.switch_core.apps.conftest import (
    APPS_HOST,
    APPS_URL,
    PACKAGE_MAX_BYTES,
    TENANT,
    World,
)
from tests.switch_core.apps.packaging import (
    INDEX,
    ITEM_TYPES,
    SCRIPT,
    hosted_manifest,
    package,
    zip_of,
)

STUDIO_URL = f"{APPS_URL}/apps/{TENANT}/studio/"
STUDIO_PATH = f"/apps/{TENANT}/studio"


def _code(response: httpx.Response) -> str:
    return str(response.json()["detail"]["code"])


async def _upload(
    world: World, data: bytes, *, note: str | None = None, user: Any = None
) -> httpx.Response:
    return await world.client.post(
        "/apps/packages",
        files={"package": ("studio.zip", data, "application/zip")},
        data={} if note is None else {"note": note},
        headers=world.as_user(user or world.admin),
    )


async def _make_live(world: World, version: int) -> httpx.Response:
    return await world.client.post(
        f"/apps/studio/versions/{version}/live", headers=world.as_user(world.admin)
    )


async def _apps(world: World, path: str, **headers: str) -> httpx.Response:
    """A browser's request on the apps address."""
    return await world.client.get(path, headers={**APPS_HOST, **headers})


async def _preview(world: World, path: str, user: Any = None) -> httpx.Response:
    """A request on the apps address by someone signed in there: the admin,
    unless `user` says who."""
    return await _apps(world, path, **world.as_user(user or world.admin))


def _ticket_of(preview_url: str) -> str:
    """The ticket a preview address from the gateway's admin routes carries."""
    address, _, query = preview_url.partition("?")
    name, _, ticket = query.partition("=")
    assert (name, address[-1]) == ("ticket", "/"), preview_url
    assert ticket.startswith("pv1."), preview_url
    return ticket


def _ticket(version: int, **overrides: Any) -> str:
    claims: dict[str, Any] = {
        "tenant": TENANT,
        "slug": "studio",
        "version": version,
        "exp": int(time.time()) + 60,
        **overrides,
    }
    return sign_preview_ticket(TEST_KEYRING, PreviewClaims(**claims))


async def _open_with(world: World, path: str, ticket: str) -> httpx.Response:
    """A browser with no session opening `path` with `ticket` in its query.
    The cookie an answer sets is read from the answer, never kept by the
    client, so each test says which cookie a request carries."""
    answer = await _apps(world, f"{path}?ticket={ticket}")
    world.client.cookies.clear()
    return answer


def _cookie(ticket: str) -> dict[str, str]:
    return {"cookie": f"{TICKET_COOKIE}={ticket}"}


async def _counts(factory: async_sessionmaker[AsyncSession]) -> tuple[int, int, int]:
    async with factory() as session:
        versions = await session.scalar(select(func.count()).select_from(AppVersion))
        files = await session.scalar(select(func.count()).select_from(AppFile))
        blobs = await session.scalar(select(func.count()).select_from(AppBlob))
    return versions or 0, files or 0, blobs or 0


# ── The manifest ─────────────────────────────────────────────────────────────


def test_screens_are_hosted_or_served_at_urls_never_both_nor_neither() -> None:
    assert check_manifest(manifest_of(hosted_manifest())).hosted
    for screens in (
        {"hosted": True, "urls": ["https://studio.example.com/"]},
        {},
        {"hosted": False},
    ):
        with pytest.raises(AppError) as refused:
            check_manifest(manifest_of(hosted_manifest(screens=screens)))
        assert refused.value.code == "INVALID_APP"


def test_items_are_kept_by_switch_or_by_a_store_never_both_nor_neither() -> None:
    kept = check_manifest(manifest_of(hosted_manifest()))
    assert (kept.kept, kept.has_store, kept.base_url) == (True, True, KEPT_STORE)
    for items in (
        {
            "store": "switch",
            "baseUrl": "https://store.example.com",
            "types": ITEM_TYPES,
        },
        {
            "store": "switch",
            "relayUrl": "http://store.example.com",
            "types": ITEM_TYPES,
        },
        {"store": "switch", "openPaths": ["/publish.py"], "types": ITEM_TYPES},
        {"types": ITEM_TYPES},
        {"store": "elsewhere", "types": ITEM_TYPES},
    ):
        with pytest.raises(AppError) as refused:
            check_manifest(manifest_of(hosted_manifest(items=items)))
        assert refused.value.code == "INVALID_APP"


@pytest.mark.parametrize("slug", ["drafts", "packages"])
def test_a_slug_the_gateways_own_routes_use_is_refused(slug: str) -> None:
    with pytest.raises(AppError, match="Switch's own routes"):
        check_manifest(manifest_of({"slug": slug, "name": "Taken"}))


async def test_with_no_apps_address_hosted_and_kept_are_refused_and_the_rest_works(
    world: World,
) -> None:
    apps = Apps(
        session_factory=world.factory,
        keyring=TEST_KEYRING,
        urls=installed_app_urls(world.factory, enabled=True, apps_url=None),
        apps_url=None,
    )
    packages = AppPackages(
        apps=apps, keyring=TEST_KEYRING, apps_url=None, max_bytes=1024
    )
    async with world.factory() as session:
        for manifest in (
            hosted_manifest(items=None),
            hosted_manifest(screens=None),
            hosted_manifest(),
        ):
            with pytest.raises(AppError) as refused:
                await apps.install(
                    session, manifest_of(manifest), created_by=world.admin.id
                )
            assert refused.value.code == "NO_APPS_ADDRESS"
            assert "APPS_URL" in refused.value.message
        with pytest.raises(AppError) as refused:
            await packages.publish(
                session, package(), note="", publisher=_publisher(world)
            )
        assert refused.value.code == "NO_APPS_ADDRESS"
        installed = await apps.install(
            session,
            manifest_of(
                {
                    "slug": "own",
                    "name": "Own",
                    "screens": {"urls": ["https://own.example.com/app/"]},
                    "items": {
                        "baseUrl": "https://store.example.com",
                        "types": ITEM_TYPES,
                    },
                }
            ),
            created_by=world.admin.id,
        )
        assert (installed.app.hosted, installed.app.kept) == (False, False)
        assert installed.app.urls == ["https://own.example.com/app/"]
        assert apps.preview_url_template(installed.app) is None


def _publisher(world: World) -> Publisher:
    return Publisher(kind="user", id=world.admin.id, name=world.admin.name)


# ── Packages and versions ────────────────────────────────────────────────────


async def test_a_package_is_kept_as_a_version_and_changes_nothing_live(
    world: World,
) -> None:
    uploaded = await _upload(world, package(), note="  first cut ")
    assert uploaded.status_code == 201, uploaded.text
    view = uploaded.json()
    # An admin's preview address carries a ticket that opens that version.
    preview_url = view.pop("previewUrl")
    assert preview_url.partition("?")[0] == f"{STUDIO_URL}@1/"
    assert ticket_opens(
        TEST_KEYRING,
        _ticket_of(preview_url),
        tenant=TENANT,
        slug="studio",
        version=1,
        now=int(time.time()),
    )
    assert {k: v for k, v in view.items() if k != "createdAt"} == {
        "slug": "studio",
        "version": 1,
        "note": "first cut",
        "files": 2,
        "bytes": len(INDEX) + len(SCRIPT),
        "publishedBy": {
            "kind": "user",
            "id": world.admin.id,
            "name": world.admin.name,
        },
        "live": False,
        "hasSource": False,
    }
    # No app yet: it is a draft, and its versions are listed all the same.
    missing = await world.client.get(
        "/apps/studio", headers=world.as_user(world.admin)
    )
    assert missing.status_code == 404
    drafts = await world.client.get(
        "/apps/drafts", headers=world.as_user(world.admin)
    )
    assert drafts.status_code == 200, drafts.text
    [draft] = drafts.json()["drafts"]
    assert (draft["slug"], draft["name"], draft["versions"]) == ("studio", "Studio", 1)
    assert draft["latest"]["version"] == 1
    listed = await world.client.get(
        "/apps/studio/versions", headers=world.as_user(world.admin)
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["liveVersion"] is None
    assert [v["version"] for v in listed.json()["versions"]] == [1]

    second = await _upload(world, package(ui={"index.html": b"<p>two"}))
    assert second.json()["version"] == 2
    assert second.json()["note"] == ""
    listed = await world.client.get(
        "/apps/studio/versions", headers=world.as_user(world.admin)
    )
    assert [v["version"] for v in listed.json()["versions"]] == [2, 1]


async def test_making_a_version_live_installs_the_app_from_its_manifest(
    world: World,
) -> None:
    assert (await _upload(world, package())).status_code == 201
    live = await _make_live(world, 1)
    assert live.status_code == 200, live.text
    body = live.json()
    # Switch keeps its items, so the secret the install made for its passes
    # is Switch's alone: none is shown.
    assert body["secret"] is None
    app = body["app"]
    assert (app["hosted"], app["liveVersion"]) == (True, 1)
    # Released clients refuse a app without this field.
    assert app["declared"] is False
    assert app["urls"] == [STUDIO_URL]
    assert app["previewUrlTemplate"] == f"{STUDIO_URL}@{{version}}/"
    assert app["store"]["kept"] is True
    assert app["store"]["baseUrl"] == kept_url(APPS_URL, app["appId"])
    assert [t["name"] for t in app["store"]["itemTypes"]] == ["page"]
    assert app["settings"] == {"colour": "green"}

    drafts = await world.client.get(
        "/apps/drafts", headers=world.as_user(world.admin)
    )
    assert drafts.json() == {"drafts": []}
    listed = await world.client.get(
        "/apps/studio/versions", headers=world.as_user(world.admin)
    )
    assert listed.json()["liveVersion"] == 1
    assert [v["live"] for v in listed.json()["versions"]] == [True]

    # The manifest reads back as it was written, with no address for the
    # store, and the marker a checked manifest holds for one is never shown.
    manifest = await world.client.get(
        "/apps/studio/manifest", headers=world.as_user(world.admin)
    )
    assert manifest.json() == {
        "slug": "studio",
        "name": "Studio",
        "items": {"store": "switch", "types": ITEM_TYPES},
        "screens": {"hosted": True},
        "settings": {"colour": "green"},
    }
    assert KEPT_STORE not in json.dumps(app)
    # And the URLs every sign-in and Origin check reads hold its address.
    assert (
        STUDIO_URL
        in await installed_app_urls(world.factory, enabled=True, apps_url=None).urls()
    )


async def test_a_later_version_changes_the_app_and_an_older_one_goes_back(
    world: World,
) -> None:
    await _upload(world, package())
    first = await _make_live(world, 1)
    app_id = first.json()["app"]["appId"]
    renamed = hosted_manifest(name="Studio two", settings={"colour": "blue"})
    await _upload(world, package(renamed, ui={"index.html": b"<p>two"}))

    # Uploaded, not live: nothing served or shown changed.
    shown = await world.client.get(
        "/apps/studio", headers=world.as_user(world.alice)
    )
    assert (shown.json()["name"], shown.json()["liveVersion"]) == ("Studio", 1)
    assert (await _apps(world, f"{STUDIO_PATH}/")).content == INDEX

    second = await _make_live(world, 2)
    assert second.status_code == 200, second.text
    # The same app, with the secret it had: none is shown.
    assert second.json()["secret"] is None
    assert second.json()["app"]["appId"] == app_id
    assert second.json()["app"]["name"] == "Studio two"
    assert second.json()["app"]["liveVersion"] == 2
    assert (await _apps(world, f"{STUDIO_PATH}/")).content == b"<p>two"

    back = await _make_live(world, 1)
    assert (back.json()["app"]["name"], back.json()["app"]["liveVersion"]) == (
        "Studio",
        1,
    )
    assert (await _apps(world, f"{STUDIO_PATH}/")).content == INDEX


async def test_a_draft_is_deleted_and_the_live_version_is_not(world: World) -> None:
    await _upload(world, package())
    await _upload(world, package(ui={"index.html": b"<p>two"}))
    await _make_live(world, 1)

    refused = await world.client.delete(
        "/apps/studio/versions/1", headers=world.as_user(world.admin)
    )
    assert (refused.status_code, _code(refused)) == (409, "VERSION_LIVE")
    deleted = await world.client.delete(
        "/apps/studio/versions/2", headers=world.as_user(world.admin)
    )
    assert deleted.status_code == 204
    again = await world.client.delete(
        "/apps/studio/versions/2", headers=world.as_user(world.admin)
    )
    assert (again.status_code, _code(again)) == (404, "NO_SUCH_VERSION")
    assert await _counts(world.factory) == (1, 2, 2)
    assert (await _preview(world, f"{STUDIO_PATH}/@2/")).status_code == 404
    missing = await _make_live(world, 2)
    assert (missing.status_code, _code(missing)) == (404, "NO_SUCH_VERSION")


async def test_removing_the_app_removes_its_versions_and_files(world: World) -> None:
    await _upload(world, package())
    await _upload(world, package(ui={"index.html": b"<p>two"}))
    await _make_live(world, 2)
    assert await _counts(world.factory) == (2, 3, 3)

    removed = await world.client.delete(
        "/apps/studio", headers=world.as_user(world.admin)
    )
    assert removed.status_code == 204
    assert await _counts(world.factory) == (0, 0, 0)
    assert (await _apps(world, f"{STUDIO_PATH}/")).status_code == 404
    assert (await _preview(world, f"{STUDIO_PATH}/@1/")).status_code == 404


async def test_someone_elses_app_is_not_a_members_to_work_on(world: World) -> None:
    await _upload(world, package())
    alice = world.as_user(world.alice)
    asks = [
        await _upload(world, package(), user=world.alice),
        await world.client.get("/apps/studio/versions", headers=alice),
        await world.client.post("/apps/studio/versions/1/live", headers=alice),
        await world.client.delete("/apps/studio/versions/1", headers=alice),
        await world.client.delete("/apps/studio", headers=alice),
        await world.client.get("/apps/studio/cover", headers=alice),
    ]
    assert [(ask.status_code, _code(ask)) for ask in asks] == [
        (403, "NOT_A_MANAGER"),
        (403, "NOT_A_MANAGER"),
        (403, "NOT_AN_ADMIN"),
        (403, "NOT_A_MANAGER"),
        (403, "NOT_A_MANAGER"),
        (403, "NOT_A_MANAGER"),
    ]
    drafts = await world.client.get("/apps/drafts", headers=alice)
    assert drafts.json() == {"drafts": []}
    assert await _counts(world.factory) == (1, 2, 2)


async def test_a_member_starts_a_app_and_makes_it_live(
    world: World,
) -> None:
    alice = world.as_user(world.alice)
    bob = world.as_user(world.bob)
    uploaded = await _upload(world, package(), user=world.alice)
    assert uploaded.status_code == 201, uploaded.text

    mine = (await world.client.get("/apps/drafts", headers=alice)).json()["drafts"]
    assert [(d["slug"], d["madeBy"]["id"]) for d in mine] == [
        ("studio", world.alice.id)
    ]
    bobs = await world.client.get("/apps/drafts", headers=bob)
    assert bobs.json() == {"drafts": []}
    versions = await world.client.get("/apps/studio/versions", headers=alice)
    assert [v["version"] for v in versions.json()["versions"]] == [1]

    refused_bob = await world.client.post(
        "/apps/studio/versions/1/live", headers=bob
    )
    assert (refused_bob.status_code, _code(refused_bob)) == (403, "NOT_AN_ADMIN")
    # Publishing live to the whole workspace requires a workspace admin (SEC-04).
    refused_alice = await world.client.post(
        "/apps/studio/versions/1/live", headers=alice
    )
    assert (refused_alice.status_code, _code(refused_alice)) == (403, "NOT_AN_ADMIN")
    made_live = await world.client.post(
        "/apps/studio/versions/1/live", headers=world.as_user(world.admin)
    )
    assert made_live.status_code == 200, made_live.text

    listed = (await world.client.get("/apps", headers=alice)).json()["apps"]
    studio = next(p for p in listed if p["slug"] == "studio")
    assert (studio["canManage"], studio["madeBy"]["id"]) == (True, world.alice.id)
    seen_by_bob = (
        await world.client.get("/apps/studio", headers=world.as_user(world.bob))
    ).json()
    assert seen_by_bob["canManage"] is False

    renamed = await world.client.patch(
        "/apps/studio",
        json={"name": "Studio two", "description": None, "color": "blue"},
        headers=alice,
    )
    assert renamed.status_code == 204, renamed.text
    seen = (await world.client.get("/apps/studio", headers=alice)).json()
    assert (seen["name"], seen["about"]["color"]) == ("Studio two", "blue")
    assert (await _upload(world, package(), user=world.alice)).status_code == 201
    # Removing an already-installed workspace app requires a workspace admin (SEC-04).
    refused_remove = await world.client.delete("/apps/studio", headers=alice)
    assert refused_remove.status_code == 403
    removed = await world.client.delete(
        "/apps/studio", headers=world.as_user(world.admin)
    )
    assert removed.status_code == 204
    assert await _counts(world.factory) == (0, 0, 0)


async def test_a_draft_is_removed_with_its_versions(world: World) -> None:
    alice = world.as_user(world.alice)
    await _upload(world, package(), user=world.alice)
    await _upload(world, package(ui={"index.html": b"<p>two"}), user=world.alice)

    removed = await world.client.delete("/apps/studio", headers=alice)
    assert removed.status_code == 204
    assert await _counts(world.factory) == (0, 0, 0)
    gone = await world.client.delete("/apps/studio", headers=alice)
    assert gone.status_code == 403


async def test_a_package_brings_how_the_app_is_shown(world: World) -> None:
    about = {
        "howItWorks": ["Describe it", "An agent builds it"],
        "color": "pink",
        "cover": "cover.png",
    }
    manifest = {**hosted_manifest(), "about": about}
    missing = await _upload(world, package(manifest))
    assert (missing.status_code, _code(missing)) == (422, "INVALID_PACKAGE")
    assert "cover.png" in missing.text

    ui = {"index.html": b"<p>one", "cover.png": b"\x89PNG picture"}
    assert (await _upload(world, package(manifest, ui=ui))).status_code == 201
    shown = {"howItWorks": about["howItWorks"], "color": "pink", "cover": "v1"}
    drafts = await world.client.get(
        "/apps/drafts", headers=world.as_user(world.admin)
    )
    assert drafts.json()["drafts"][0]["about"] == shown

    assert (await _make_live(world, 1)).status_code == 200
    alice = world.as_user(world.alice)
    studio = (await world.client.get("/apps/studio", headers=alice)).json()
    assert studio["about"] == shown
    cover = await world.client.get("/apps/studio/cover", headers=alice)
    assert (cover.status_code, cover.headers["content-type"]) == (200, "image/png")
    assert cover.content == b"\x89PNG picture"
    manifest_now = await world.client.get(
        "/apps/studio/manifest", headers=world.as_user(world.admin)
    )
    assert manifest_now.json()["about"] == about


async def test_a_package_that_is_not_one_is_refused_saying_why(world: World) -> None:
    def with_manifest(manifest: dict[str, Any]) -> bytes:
        return package(manifest)

    cases: list[tuple[bytes, int, str, str]] = [
        (b"not a zip", 422, "INVALID_PACKAGE", "not a zip"),
        (zip_of({"ui/index.html": INDEX}), 422, "INVALID_PACKAGE", "no app.json"),
        (
            zip_of({"app.json": b"{nope", "ui/index.html": INDEX}),
            422,
            "INVALID_PACKAGE",
            "not JSON",
        ),
        (package(ui={"main.js": SCRIPT}), 422, "INVALID_PACKAGE", "no ui/index.html"),
        (
            zip_of(
                {
                    "app.json": json.dumps(hosted_manifest()).encode(),
                    "ui/index.html": INDEX,
                    "server/app.py": b"",
                }
            ),
            422,
            "INVALID_PACKAGE",
            "'server/app.py'",
        ),
        (
            with_manifest(
                hosted_manifest(screens={"urls": ["https://own.example.com/"]})
            ),
            422,
            "INVALID_PACKAGE",
            '"hosted": true',
        ),
        (
            with_manifest(
                hosted_manifest(
                    items={
                        "store": "switch",
                        "types": [
                            {
                                "name": "page",
                                "instructionsFile": "page.md",
                                "accesses": ["read", "write"],
                            }
                        ],
                    }
                )
            ),
            422,
            "INVALID_PACKAGE",
            "instructionsFile",
        ),
        (with_manifest(hosted_manifest(slug="Not A Slug")), 422, "INVALID_APP", ""),
        (
            package(ui={"index.html": b"0" * (PACKAGE_MAX_BYTES + 1)}),
            413,
            "PACKAGE_TOO_LARGE",
            f"{PACKAGE_MAX_BYTES:,} bytes",
        ),
    ]
    for data, status, code, said in cases:
        refused = await _upload(world, data)
        assert (refused.status_code, _code(refused)) == (status, code), refused.text
        assert said in refused.json()["detail"]["message"]
    too_long = await _upload(world, package(), note="n" * 501)
    assert (too_long.status_code, _code(too_long)) == (422, "INVALID_PACKAGE")
    not_a_form = await world.client.post(
        "/apps/packages", json={}, headers=world.as_user(world.admin)
    )
    assert (not_a_form.status_code, _code(not_a_form)) == (415, "NOT_A_PACKAGE")
    no_file = await world.client.post(
        "/apps/packages", data={"note": "x"}, headers=world.as_user(world.admin)
    )
    assert no_file.status_code == 415
    assert await _counts(world.factory) == (0, 0, 0)


async def test_a_folder_zipped_whole_is_a_package_too(world: World) -> None:
    whole = zip_of(
        {
            "studio/app.json": json.dumps(hosted_manifest()).encode(),
            "studio/ui/index.html": INDEX,
            "__MACOSX/studio/._app.json": b"\x00",
        }
    )
    uploaded = await _upload(world, whole)
    assert uploaded.status_code == 201, uploaded.text
    assert uploaded.json()["files"] == 1


async def test_changing_a_hosted_app_to_its_own_screens_stops_serving_it(
    world: World,
) -> None:
    await _upload(world, package())
    await _make_live(world, 1)
    changed = await world.client.put(
        "/apps/studio",
        json=hosted_manifest(screens={"urls": ["https://studio.example.com/"]}),
        headers=world.as_user(world.admin),
    )
    assert changed.status_code == 200, changed.text
    app = changed.json()["app"]
    assert (app["hosted"], app["liveVersion"], app["previewUrlTemplate"]) == (
        False,
        None,
        None,
    )
    assert app["urls"] == ["https://studio.example.com/"]
    assert (await _apps(world, f"{STUDIO_PATH}/")).status_code == 404


# ── Serving ──────────────────────────────────────────────────────────────────


async def test_the_live_version_is_served_on_the_apps_address(world: World) -> None:
    await _upload(world, package())
    await _make_live(world, 1)

    page = await _apps(world, f"{STUDIO_PATH}/")
    assert page.status_code == 200, page.text
    assert page.content == INDEX
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    assert page.headers["cache-control"] == "no-cache"
    assert page.headers["x-content-type-options"] == "nosniff"
    # Hosted apps carry a strict frame-ancestors CSP (SEC-03).
    csp = page.headers["content-security-policy"]
    assert "frame-ancestors" in csp

    script = await _apps(world, f"{STUDIO_PATH}/assets/app-1a2b.js")
    assert script.content == SCRIPT
    assert script.headers["content-type"] == "text/javascript; charset=utf-8"
    assert script.headers["cache-control"] == "public, max-age=31536000, immutable"
    etag = script.headers["etag"]
    unchanged = await _apps(
        world, f"{STUDIO_PATH}/assets/app-1a2b.js", **{"if-none-match": etag}
    )
    assert (unchanged.status_code, unchanged.content) == (304, b"")

    # A single-page app's own routes are its index; a missing file is not.
    route = await _apps(world, f"{STUDIO_PATH}/rooms/42")
    assert (route.status_code, route.content) == (200, INDEX)
    missing = await _apps(world, f"{STUDIO_PATH}/assets/gone.js")
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("text/plain")

    bare = await _apps(world, STUDIO_PATH)
    assert (bare.status_code, bare.headers["location"]) == (308, f"{STUDIO_PATH}/")


async def test_any_version_is_served_at_its_own_address_to_an_admin_live_or_not(
    world: World,
) -> None:
    await _upload(world, package())
    # A draft, with no app installed: looked at before it is made live.
    preview = await _preview(world, f"{STUDIO_PATH}/@1/")
    assert (preview.status_code, preview.content) == (200, INDEX)
    assert preview.headers["cache-control"] == "private, no-cache"
    script = await _preview(world, f"{STUDIO_PATH}/@1/assets/app-1a2b.js")
    assert (script.content, script.headers["cache-control"]) == (
        SCRIPT,
        "private, no-cache",
    )
    bare = await _apps(world, f"{STUDIO_PATH}/@1")
    assert (bare.status_code, bare.headers["location"]) == (308, f"{STUDIO_PATH}/@1/")
    # Nothing is live, so the app's own address serves nothing.
    assert (await _apps(world, f"{STUDIO_PATH}/")).status_code == 404
    assert (await _preview(world, f"{STUDIO_PATH}/@2/")).status_code == 404
    assert (await _preview(world, f"{STUDIO_PATH}/@0/")).status_code == 404


async def test_a_preview_is_for_a_signed_in_admin_and_what_is_live_for_anyone(
    world: World,
) -> None:
    await _upload(world, package())
    await _upload(world, package(ui={"index.html": b"<p>two"}))
    await _make_live(world, 1)

    for path in (f"{STUDIO_PATH}/@2/", f"{STUDIO_PATH}/@1/", f"{STUDIO_PATH}/@9/"):
        signed_out = await _apps(world, path)
        assert signed_out.status_code == 401, path
        assert "sign in to Switch" in signed_out.text
        assert signed_out.headers["content-type"].startswith("text/plain")
        member = await _preview(world, path, world.alice)
        assert member.status_code == 404, path
        assert "admin of its workspace" in member.text
        for refused in (signed_out, member):
            assert b"<p>two" not in refused.content
            assert INDEX not in refused.content
    assert (await _preview(world, f"{STUDIO_PATH}/@2/")).content == b"<p>two"
    # What is live needs nobody signed in.
    live = await _apps(world, f"{STUDIO_PATH}/")
    assert (live.status_code, live.content) == (200, INDEX)


async def test_a_ticket_opens_its_version_and_is_kept_as_a_cookie_for_it_alone(
    world: World,
) -> None:
    await _upload(world, package())
    await _upload(world, package(ui={"index.html": b"<p>two"}))
    ticket = _ticket(2)

    # Nobody is signed in: the ticket is taken out of the address, which is
    # answered again without it.
    opened = await _open_with(world, f"{STUDIO_PATH}/@2/", ticket)
    assert opened.status_code == 303, opened.text
    assert opened.headers["location"] == f"{STUDIO_PATH}/@2/"
    assert opened.headers["cache-control"] == "no-store"
    assert b"<p>two" not in opened.content
    kept = SimpleCookie(opened.headers["set-cookie"])[TICKET_COOKIE]
    assert kept.value == ticket
    assert kept["path"] == f"{STUDIO_PATH}/@2/"
    assert kept["max-age"] == str(PREVIEW_TICKET_SECONDS)
    assert (kept["httponly"], kept["secure"]) == (True, True)
    assert kept["samesite"].lower() == "lax"

    page = await _apps(world, f"{STUDIO_PATH}/@2/", **_cookie(ticket))
    assert (page.status_code, page.content) == (200, b"<p>two")
    assert page.headers["cache-control"] == "private, no-cache"
    assert "set-cookie" not in page.headers
    # A single-page app's own routes too.
    route = await _apps(world, f"{STUDIO_PATH}/@2/rooms/42", **_cookie(ticket))
    assert (route.status_code, route.content) == (200, b"<p>two")

    # A path under the version is opened the same way.
    deep = await _open_with(world, f"{STUDIO_PATH}/@1/assets/app-1a2b.js", _ticket(1))
    assert deep.status_code == 303
    assert deep.headers["location"] == f"{STUDIO_PATH}/@1/assets/app-1a2b.js"
    assert SimpleCookie(deep.headers["set-cookie"])[TICKET_COOKIE]["path"] == (
        f"{STUDIO_PATH}/@1/"
    )
    script = await _apps(
        world, f"{STUDIO_PATH}/@1/assets/app-1a2b.js", **_cookie(_ticket(1))
    )
    assert (script.status_code, script.content) == (200, SCRIPT)

    # The cookie is that version's: sent for another, it opens nothing.
    other = await _apps(world, f"{STUDIO_PATH}/@1/", **_cookie(ticket))
    assert other.status_code == 401
    assert INDEX not in other.content
    # And with no cookie the version is as closed as it was.
    assert (await _apps(world, f"{STUDIO_PATH}/@2/")).status_code == 401

    # A ticket for a version there is not opens nothing there is.
    missing = _ticket(9)
    assert (await _open_with(world, f"{STUDIO_PATH}/@9/", missing)).status_code == 303
    assert (
        await _apps(world, f"{STUDIO_PATH}/@9/", **_cookie(missing))
    ).status_code == 404


async def test_a_ticket_that_does_not_open_the_version_leaves_the_session_to_decide(
    world: World,
) -> None:
    await _upload(world, package())
    await _upload(world, package(ui={"index.html": b"<p>two"}))
    path = f"{STUDIO_PATH}/@2/"
    elsewhere = Keyring.parse("other:" + "z" * 40, legacy_secret=None)
    tickets = {
        "another version's": _ticket(1),
        "another app's": _ticket(2, slug="other"),
        "another workspace's": _ticket(
            2, tenant="11111111-1111-1111-1111-111111111111"
        ),
        "expired": _ticket(2, exp=int(time.time()) - 1),
        "forged": sign_preview_ticket(
            elsewhere,
            PreviewClaims(
                tenant=TENANT, slug="studio", version=2, exp=int(time.time()) + 60
            ),
        ),
        # Version 2's claims under the signature of version 1's.
        "changed": ".".join([*_ticket(2).split(".")[:2], _ticket(1).split(".")[2]]),
        "no ticket": "pv1.e30.e30",
        "empty": "",
    }
    for what, ticket in tickets.items():
        signed_out = await _open_with(world, path, ticket)
        assert signed_out.status_code == 401, what
        assert "sign in to Switch" in signed_out.text
        assert "set-cookie" not in signed_out.headers, what
        assert b"<p>two" not in signed_out.content
        as_cookie = await _apps(world, path, **_cookie(ticket))
        assert as_cookie.status_code == 401, what

        member = await world.client.get(
            f"{path}?ticket={ticket}",
            headers={**APPS_HOST, **world.as_user(world.alice)},
        )
        assert member.status_code == 404, what
        assert "admin of its workspace" in member.text
        assert b"<p>two" not in member.content

        # An admin signed in there needs none, and is not sent elsewhere.
        admin = await world.client.get(
            f"{path}?ticket={ticket}",
            headers={**APPS_HOST, **world.as_user(world.admin)},
        )
        assert (admin.status_code, admin.content) == (200, b"<p>two"), what
        assert "set-cookie" not in admin.headers, what


async def test_the_gateway_gives_an_admin_a_ticket_and_an_agents_address_has_none(
    world: World,
) -> None:
    uploaded = await _upload(world, package())
    await _upload(world, package(ui={"index.html": b"<p>two"}))
    drafts = await world.client.get(
        "/apps/drafts", headers=world.as_user(world.admin)
    )
    listed = await world.client.get(
        "/apps/studio/versions", headers=world.as_user(world.admin)
    )
    addresses = {
        1: [uploaded.json()["previewUrl"], listed.json()["versions"][1]["previewUrl"]],
        2: [
            drafts.json()["drafts"][0]["latest"]["previewUrl"],
            listed.json()["versions"][0]["previewUrl"],
        ],
    }
    shown = {1: INDEX, 2: b"<p>two"}
    for version, given in addresses.items():
        for address in given:
            parts = urlsplit(address)
            assert f"{parts.scheme}://{parts.netloc}" == APPS_URL
            assert parts.path == f"{STUDIO_PATH}/@{version}/"
            ticket = _ticket_of(address)
            # Opened by a browser signed in nowhere on the apps address.
            opened = await _open_with(world, parts.path, ticket)
            assert opened.status_code == 303, address
            assert opened.headers["location"] == parts.path
            page = await _apps(world, parts.path, **_cookie(ticket))
            assert (page.status_code, page.content) == (200, shown[version])
            # It is that version's ticket and no other's.
            other = f"{STUDIO_PATH}/@{3 - version}/"
            assert (await _open_with(world, other, ticket)).status_code == 401

    # What an agent is told, and the template a app's view carries, hold
    # the address alone.
    async with world.factory() as session:
        versions = await world.packages.versions(session, "studio")
    for uploaded_version in versions:
        bare = world.packages.preview_url(uploaded_version)
        assert bare == f"{STUDIO_URL}@{uploaded_version.version}/"
        ticketed = world.packages.ticketed_preview_url(uploaded_version)
        assert ticketed is not None
        assert ticketed.partition("?")[0] == bare
    live = await _make_live(world, 1)
    assert live.json()["app"]["previewUrlTemplate"] == f"{STUDIO_URL}@{{version}}/"


async def test_a_ticket_opens_nothing_but_a_preview(world: World) -> None:
    await _upload(world, package())
    await _make_live(world, 1)
    ticket = _ticket(1)
    # What is live is served to anyone, the ticket ignored and kept nowhere.
    live = await _open_with(world, f"{STUDIO_PATH}/", ticket)
    assert (live.status_code, live.content) == (200, INDEX)
    assert "set-cookie" not in live.headers
    # On any other host there is nothing to open.
    elsewhere = await world.client.get(
        f"{STUDIO_PATH}/@1/?ticket={ticket}", headers={"host": "switch.test"}
    )
    assert elsewhere.status_code == 404
    assert "set-cookie" not in elsewhere.headers
    world.client.cookies.clear()


@pytest.mark.parametrize(
    "host",
    [
        "switch.test",
        "switch.example.com",
        "apps.example.com:8443",
        "apps.example.com.evil.example",
    ],
)
async def test_nothing_is_served_on_any_other_host(world: World, host: str) -> None:
    """The boundary: where the dashboard is served from Switch's own host, a
    hosted app's code is never served there."""
    await _upload(world, package())
    await _make_live(world, 1)
    for path in (
        STUDIO_PATH,
        f"{STUDIO_PATH}/",
        f"{STUDIO_PATH}/assets/app-1a2b.js",
        f"{STUDIO_PATH}/@1/",
        f"{STUDIO_PATH}/rooms/42",
    ):
        elsewhere = await world.client.get(path, headers={"host": host})
        assert elsewhere.status_code == 404, path
        assert elsewhere.json() == {"detail": "Not Found"}
        assert INDEX not in elsewhere.content
    # With no `Host` override the request is the test client's own.
    assert (await world.client.get(f"{STUDIO_PATH}/")).status_code == 404


async def test_a_server_with_no_apps_address_serves_no_hosted_screens(
    world: World,
) -> None:
    await _upload(world, package())
    await _make_live(world, 1)
    app = FastAPI()

    async def admin(_request: Any, _tenant_id: str) -> Viewer:
        return Viewer.ADMIN

    app.include_router(
        create_hosted_router(
            world.factory, apps_url=None, keyring=TEST_KEYRING, viewer_of=admin
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=APPS_URL
    ) as client:
        assert (await client.get(f"{STUDIO_PATH}/")).status_code == 404


async def test_another_workspaces_address_serves_nothing(world: World) -> None:
    await _upload(world, package())
    await _make_live(world, 1)
    other = "11111111-1111-1111-1111-111111111111"
    assert (await _apps(world, f"/apps/{other}/studio/")).status_code == 404
    assert (await _apps(world, "/apps/not a tenant/studio/")).status_code == 404
    assert (await _apps(world, f"/apps/{TENANT}/no-such/")).status_code == 404
    # A app that hosts its own screens has nothing here either.
    assert (await _apps(world, f"/apps/{TENANT}/playground/")).status_code == 404


# ── Signing in from the apps address ─────────────────────────────────────────


async def test_a_hosted_apps_origin_may_sign_in_and_make_changes(world: World) -> None:
    """The app calls `/gateway` on its own host. Its address is the app's
    one URL, so `GET /auth/config` lists it (it answers `InstalledAppUrls.urls`)
    and the Origin check takes its origin for sign-in and for changes."""
    urls = installed_app_urls(world.factory, enabled=True, apps_url=APPS_URL)
    # Before anything is installed too: a first version's preview calls the
    # gateway from the apps address. A server with no apps address has none.
    assert APPS_URL in await urls.origins()
    assert STUDIO_URL not in await urls.urls()
    assert (
        APPS_URL
        not in await installed_app_urls(
            world.factory, enabled=True, apps_url=None
        ).origins()
    )
    assert not await installed_app_urls(
        world.factory, enabled=False, apps_url=APPS_URL
    ).urls()
    await _upload(world, package())
    await _make_live(world, 1)
    urls.forget()
    assert STUDIO_URL in await urls.urls()
    assert APPS_URL in await urls.origins()

    app = FastAPI()

    @app.post("/auth/login")
    async def login() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/change")
    async def change() -> dict[str, bool]:
        return {"ok": True}

    app.add_middleware(
        OriginCheckMiddleware,
        allowed=frozenset({"https://switch.example.com"}),
        installed=urls.origins,
    )
    client = TestClient(app, base_url=APPS_URL)
    from_app = {"origin": APPS_URL, "sec-fetch-site": "same-origin"}
    session = {"cookie": "switch_auth=session-token"}
    assert client.post("/auth/login", headers=from_app).status_code == 200
    assert client.post("/change", headers={**from_app, **session}).status_code == 200
    elsewhere = {"origin": "https://evil.example.com", "sec-fetch-site": "cross-site"}
    for refused in (
        client.post("/auth/login", headers=elsewhere),
        client.post("/change", headers={**elsewhere, **session}),
    ):
        assert (refused.status_code, refused.json()) == (403, {"detail": REFUSAL})


async def test_the_app_row_holds_the_kept_stores_address_for_people(
    world: World,
) -> None:
    await _upload(world, package())
    live = await _make_live(world, 1)
    async with world.factory() as session:
        app = await session.scalar(select(App).where(App.slug == "studio"))
        assert app is not None
        assert (app.kept, app.hosted, app.live_version) == (True, True, 1)
        assert app.id == live.json()["app"]["appId"]
        assert app.base_url == f"{APPS_URL}/apps/v1/kept/{app.id}"
        # Shown to nobody, and kept: passes to its items are signed with it.
        assert app.encrypted_secret is not None
        assert len(TEST_KEYRING.decrypt(app.encrypted_secret)) >= 40
        assert app.relay_url is None
    # A later version is the same app at the same address.
    await _upload(world, package(hosted_manifest(name="Studio two")))
    await _make_live(world, 2)
    async with world.factory() as session:
        again = await session.scalar(select(App).where(App.slug == "studio"))
        assert again is not None
        assert (again.id, again.base_url) == (app.id, app.base_url)
        assert again.encrypted_secret == app.encrypted_secret


PNG = b"\x89PNG\r\n\x1a\n" + b"picture"


async def test_how_a_app_is_shown_is_the_workspaces_and_outlives_a_version(
    world: World,
) -> None:
    admin = world.as_user(world.admin)
    await _upload(world, package())
    assert (await _make_live(world, 1)).status_code == 200

    changed = await world.client.patch(
        "/apps/studio",
        json={"name": "Atelier", "description": "Ours.", "color": "blue"},
        headers=admin,
    )
    assert changed.status_code == 204, changed.text
    not_an_image = await world.client.put(
        "/apps/studio/cover",
        files={"image": ("cover.png", b"PK\x03\x04 a zip", "image/png")},
        headers=admin,
    )
    assert (not_an_image.status_code, _code(not_an_image)) == (415, "NOT_AN_IMAGE")
    covered = await world.client.put(
        "/apps/studio/cover",
        files={"image": ("cover.png", PNG, "image/png")},
        headers=admin,
    )
    assert covered.status_code == 204, covered.text

    await _upload(world, package(hosted_manifest(name="Studio two")))
    assert (await _make_live(world, 2)).status_code == 200
    studio = (await world.client.get("/apps/studio", headers=admin)).json()
    assert (studio["name"], studio["description"], studio["liveVersion"]) == (
        "Atelier",
        "Ours.",
        2,
    )
    assert studio["about"]["color"] == "blue"
    assert studio["about"]["cover"].startswith("own-")
    cover = await world.client.get("/apps/studio/cover", headers=admin)
    assert (cover.status_code, cover.content) == (200, PNG)

    removed = await world.client.delete("/apps/studio/cover", headers=admin)
    assert removed.status_code == 204
    gone = await world.client.get("/apps/studio/cover", headers=admin)
    assert (gone.status_code, _code(gone)) == (404, "NO_COVER")

    bob = world.as_user(world.bob)
    refused = [
        await world.client.put(
            "/apps/studio/cover",
            files={"image": ("cover.png", PNG, "image/png")},
            headers=bob,
        ),
        await world.client.delete("/apps/studio/cover", headers=bob),
        await world.client.put(
            "/apps/studio/setup", json={"values": {}}, headers=bob
        ),
    ]
    assert [ask.status_code for ask in refused] == [403, 403, 403]


async def test_a_app_says_what_it_needs_and_the_workspace_fills_it_in(
    world: World,
) -> None:
    admin = world.as_user(world.admin)
    setup = [
        {
            "key": "channel",
            "type": "text",
            "label": "Channel",
            "description": "Where it posts.",
            "required": True,
        },
        {
            "key": "colour",
            "type": "choice",
            "label": "Colour",
            "description": "The colour of its pages.",
            "options": ["green", "blue"],
        },
    ]
    await _upload(world, package({**hosted_manifest(), "setup": setup}))
    assert (await _make_live(world, 1)).status_code == 200

    studio = (await world.client.get("/apps/studio", headers=admin)).json()
    assert studio["needsSetup"] == 1
    assert [(slot["key"], slot["value"]) for slot in studio["setup"]] == [
        ("channel", ""),
        ("colour", "green"),
    ]

    answers = [
        await world.client.put(
            "/apps/studio/setup", json={"values": values}, headers=admin
        )
        for values in ({"nothing": "x"}, {"colour": "red"})
    ]
    assert [(ask.status_code, _code(ask)) for ask in answers] == [
        (422, "NO_SUCH_SETUP"),
        (422, "INVALID_SETUP"),
    ]

    filled = await world.client.put(
        "/apps/studio/setup",
        json={"values": {"channel": "#studio", "colour": "blue"}},
        headers=admin,
    )
    assert filled.status_code == 204, filled.text
    await _upload(world, package({**hosted_manifest(), "setup": setup}))
    assert (await _make_live(world, 2)).status_code == 200
    studio = (await world.client.get("/apps/studio", headers=admin)).json()
    assert studio["needsSetup"] == 0
    assert [(slot["key"], slot["value"]) for slot in studio["setup"]] == [
        ("channel", "#studio"),
        ("colour", "blue"),
    ]


async def test_malformed_multipart_uploads_are_refused_with_415(world: World) -> None:
    admin = world.as_user(world.admin)
    headers = {
        **admin,
        "content-type": "multipart/form-data; boundary=abc",
    }
    body = b"--abc\r\nFalse--abc--\r\n"

    pkg = await world.client.post("/apps/packages", content=body, headers=headers)
    assert (pkg.status_code, _code(pkg)) == (415, "NOT_A_PACKAGE"), pkg.text

    cover = await world.client.put(
        "/apps/studio/cover", content=body, headers=headers
    )
    assert (cover.status_code, _code(cover)) == (415, "NOT_AN_IMAGE"), cover.text


@pytest.mark.parametrize("version", [9_223_372_036_854_775_808, -2_029_680_200_996, 0])
async def test_out_of_range_app_version_is_refused_with_422(
    world: World, version: int
) -> None:
    admin = world.as_user(world.admin)

    live = await world.client.post(
        f"/apps/studio/versions/{version}/live", headers=admin
    )
    assert live.status_code == 422, live.text

    removed = await world.client.delete(
        f"/apps/studio/versions/{version}", headers=admin
    )
    assert removed.status_code == 422, removed.text


async def test_package_source_is_stored_in_object_store_and_exported_without_serving_under_ui(
    world: World,
) -> None:
    import io
    import zipfile

    from switch_core.apps.object_storage import (
        InMemoryObjectStore,
        best_effort_delete_workspace_objects,
        set_active_object_store,
    )

    store = InMemoryObjectStore(prefix="env")
    world.packages._object_store = store
    world.item_files.object_store = store
    admin = world.as_user(world.admin)
    alice = world.as_user(world.alice)

    source_files = {
        "package.json": b'{"name":"studio-app"}',
        "src/app/App.tsx": b"export function App() { return null; }\n",
    }
    # v1 without source
    up1 = await _upload(world, package())
    assert up1.status_code == 201, up1.text
    assert up1.json()["hasSource"] is False

    # v2 with source -> stored in object store, never in ui/
    up2 = await _upload(world, package(source=source_files))
    assert up2.status_code == 201, up2.text
    assert up2.json()["hasSource"] is True
    assert len(store.objects) == 1
    source_key = next(iter(store.objects))
    assert source_key.startswith(f"env/{TENANT}/packages/studio/")

    # Before live: non-manager cannot export draft v2, admin can
    assert (
        await world.client.get("/apps/studio/export", headers=alice)
    ).status_code == 403
    assert (
        await world.client.get("/apps/studio/versions/2/export", headers=alice)
    ).status_code == 403
    assert (
        await world.client.get("/apps/studio/versions/1/export", headers=admin)
    ).status_code == 404

    # Make v2 live
    assert (await _make_live(world, 2)).status_code == 200
    listed = (await world.client.get("/apps/studio", headers=alice)).json()
    assert listed["hasSource"] is True

    # Source is never served under hosted ui/
    leaked = await _apps(world, f"{STUDIO_PATH}/source/package.json")
    assert leaked.status_code == 404

    # Exporting source is restricted to workspace admins and the app's maker.
    refused_export = await world.client.get("/apps/studio/export", headers=alice)
    assert refused_export.status_code == 403
    exported = await world.client.get("/apps/studio/export", headers=admin)
    assert exported.status_code == 200, exported.text
    assert exported.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        names = set(archive.namelist())
        assert "index.html" in names
        assert "assets/app-1a2b.js" in names
        assert "source/package.json" in names
        assert "source/src/app/App.tsx" in names
        assert archive.read("source/package.json") == source_files["package.json"]

    # v3 with source, then delete v3 -> object is removed from S3
    up3 = await _upload(world, package(source={"README.md": b"v3"}))
    assert up3.status_code == 201
    assert len(store.objects) == 2
    deleted = await world.client.delete("/apps/studio/versions/3", headers=admin)
    assert deleted.status_code == 204, deleted.text
    assert len(store.objects) == 1
    assert source_key in store.objects

    # Workspace deletion sweeps remaining package objects too
    set_active_object_store(store)
    try:
        await best_effort_delete_workspace_objects(TENANT)
    finally:
        set_active_object_store(None)
    assert store.objects == {}


async def test_package_source_falls_back_to_app_blobs_without_object_store(
    world: World,
) -> None:
    import io
    import zipfile

    world.packages._object_store = None
    admin = world.as_user(world.admin)

    up = await _upload(world, package(source={"src/main.ts": b"console.log(1)\n"}))
    assert up.status_code == 201, up.text
    assert up.json()["hasSource"] is True

    exported = await world.client.get(
        "/apps/studio/versions/1/export", headers=admin
    )
    assert exported.status_code == 200, exported.text
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        assert archive.read("source/src/main.ts") == b"console.log(1)\n"
        assert archive.read("index.html") == INDEX
