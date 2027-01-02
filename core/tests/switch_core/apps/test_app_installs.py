"""Installing apps through `/apps`, against real Postgres: who may,
the rules every write is held to, what anyone in the workspace is shown of a
app, its store's secret, and how soon the URLs a app's screens are
served at count in another process.
"""

from __future__ import annotations

import copy
from typing import Any

import httpx

from switch_core.apps.urls import InstalledAppUrls
from tests.switch_core.apps.conftest import World, playground_manifest

ITEM_TYPES = [
    {
        "name": "sample",
        "instructions": "Open the sample with the pass.",
        "accesses": ["read", "write"],
    }
]


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _lab(**overrides: Any) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "slug": "lab",
        "name": "Lab",
        "screens": {"urls": ["https://lab.example.com/app/"]},
        "rooms": {
            "kinds": ["experiment"],
            "actions": [
                {
                    "name": "new-experiment",
                    "title": "New experiment",
                    "agentsMayRun": False,
                    "template": {
                        "version": 2,
                        "params": {"topic": {"type": "string"}},
                        "resources": {
                            "lab": {
                                "type": "room",
                                "name": "{topic}",
                                "description": "An experiment",
                                "bridge": "Switch Console",
                                "kind": "experiment",
                            }
                        },
                    },
                }
            ],
        },
        "settings": {"colour": "green"},
    }
    manifest.update(overrides)
    return manifest


def _with_kinds(manifest: dict[str, Any], kinds: list[str]) -> dict[str, Any]:
    return {**manifest, "rooms": {**manifest["rooms"], "kinds": kinds}}


def _code(response: httpx.Response) -> str:
    return str(response.json()["detail"]["code"])


async def _install(world: World, manifest: dict[str, Any]) -> httpx.Response:
    return await world.client.post(
        "/apps", json=manifest, headers=world.as_user(world.admin)
    )


async def _replace(world: World, manifest: dict[str, Any]) -> httpx.Response:
    return await world.client.put(
        f"/apps/{manifest['slug']}",
        json=manifest,
        headers=world.as_user(world.admin),
    )


async def test_anyone_in_the_workspace_sees_the_apps_and_what_their_actions_take(
    world: World,
) -> None:
    listed = await world.client.get("/apps", headers=world.as_user(world.bob))
    one = await world.client.get(
        "/apps/playground", headers=world.as_user(world.bob)
    )

    assert listed.status_code == 200, listed.text
    assert listed.json()["apps"] == [one.json()]
    app = one.json()
    manifest = playground_manifest()
    assert {
        k: v
        for k, v in app.items()
        if k not in ("appId", "createdAt", "actions", "agents")
    } == {
        "slug": "playground",
        "name": "Design playground",
        "description": manifest["description"],
        "store": {
            "baseUrl": manifest["items"]["baseUrl"],
            "itemTypes": manifest["items"]["types"],
            "relayUrl": None,
            "kept": False,
            "openPaths": ["/publish.py"],
            "selfCheckedPaths": ["/v/"],
        },
        "urls": ["http://localhost:5174/"],
        "roomKinds": ["design"],
        "settings": {"designerAgent": "designer"},
        "declared": False,
        "hosted": False,
        "liveVersion": None,
        "hasSource": False,
        "previewUrlTemplate": None,
        "madeBy": None,
        "canManage": False,
        "about": {"howItWorks": [], "color": None, "cover": None},
        "setup": [],
        "needsSetup": 0,
        "official": False,
        "officialSlug": None,
        "officialPinnedVersion": None,
        "visibility": "workspace",
        "disabledByOperator": False,
    }
    assert app["agents"] == manifest["agents"]
    [action] = app["actions"]
    assert set(action) == {"name", "title", "agentsMayRun", "params"}
    assert [p["name"] for p in action["params"]] == [
        "name",
        "designer",
        "other_agents",
        "people",
        "route_to_designer",
        "brief",
    ]
    assert action["params"][3] == {
        "name": "people",
        "type": "person",
        "multiple": True,
        "required": False,
        "default": None,
        "description": action["params"][3]["description"],
    }


async def test_an_admin_installs_changes_and_removes_a_app(world: World) -> None:
    installed = await _install(world, _lab())
    assert installed.status_code == 201, installed.text
    assert installed.json()["app"]["store"] is None
    assert installed.json()["secret"] is None

    again = await _install(world, _lab())
    assert (again.status_code, _code(again)) == (409, "APP_EXISTS")

    as_installed = await world.client.get(
        "/apps/lab/manifest", headers=world.as_user(world.admin)
    )
    assert as_installed.status_code == 200, as_installed.text
    assert as_installed.json() == _lab()

    changed = await _replace(world, _lab(name="Laboratory"))
    assert changed.status_code == 200, changed.text
    assert changed.json()["app"]["name"] == "Laboratory"
    assert (
        changed.json()["app"]["appId"] == installed.json()["app"]["appId"]
    )

    renamed = await world.client.put(
        "/apps/lab", json=_lab(slug="other"), headers=world.as_user(world.admin)
    )
    assert (renamed.status_code, _code(renamed)) == (422, "SLUG_CHANGED")

    removed = await world.client.delete(
        "/apps/lab", headers=world.as_user(world.admin)
    )
    assert removed.status_code == 204
    gone = await world.client.get("/apps/lab", headers=world.as_user(world.bob))
    assert (gone.status_code, _code(gone)) == (404, "NO_SUCH_APP")


async def test_a_app_given_items_gets_a_secret_and_keeps_it_until_they_go(
    world: World,
) -> None:
    with_items = _lab(
        items={"baseUrl": "https://lab.example.com/store", "types": ITEM_TYPES}
    )
    assert (await _install(world, _lab())).status_code == 201
    no_store = await world.client.post(
        "/apps/lab/secret", headers=world.as_user(world.admin)
    )
    assert (no_store.status_code, _code(no_store)) == (409, "NO_STORE")

    given = await _replace(world, with_items)
    assert given.status_code == 200, given.text
    secret = given.json()["secret"]
    assert secret
    assert given.json()["app"]["store"] == {
        "baseUrl": "https://lab.example.com/store",
        "itemTypes": ITEM_TYPES,
        "relayUrl": None,
        "kept": False,
        "openPaths": [],
        "selfCheckedPaths": [],
    }

    kept = await _replace(world, {**with_items, "name": "Laboratory"})
    assert kept.status_code == 200, kept.text
    assert kept.json()["secret"] is None

    rotated = await world.client.post(
        "/apps/lab/secret", headers=world.as_user(world.admin)
    )
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["secret"] not in (None, secret)

    taken = await _replace(world, _lab())
    assert taken.status_code == 200, taken.text
    assert (taken.json()["app"]["store"], taken.json()["secret"]) == (None, None)


async def test_only_an_admin_manages_apps(world: World) -> None:
    bob = world.as_user(world.bob)
    asks = [
        await world.client.post("/apps", json=_lab(), headers=bob),
        await world.client.put("/apps/playground", json=_lab(), headers=bob),
        await world.client.post("/apps/playground/secret", headers=bob),
        await world.client.delete("/apps/playground", headers=bob),
        await world.client.get("/apps/playground/manifest", headers=bob),
        await world.client.patch(
            "/apps/playground",
            json={"name": "Renamed", "description": None, "color": None},
            headers=bob,
        ),
    ]
    assert [(ask.status_code, _code(ask)) for ask in asks] == [
        (403, "NOT_AN_ADMIN"),
        (403, "NOT_AN_ADMIN"),
        (403, "NOT_AN_ADMIN"),
        (403, "NOT_AN_ADMIN"),
        (403, "NOT_A_MANAGER"),
        (403, "NOT_A_MANAGER"),
    ]


async def test_an_admin_manages_every_installed_app(world: World) -> None:
    admin = world.as_user(world.admin)
    listed = (await world.client.get("/apps/playground", headers=admin)).json()
    assert listed["canManage"] is True

    rotated = await world.client.post("/apps/playground/secret", headers=admin)
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["secret"] is not None

    manifest = {**playground_manifest(), "name": "Playground, renamed"}
    changed = await _replace(world, manifest)
    assert changed.status_code == 200, changed.text
    assert changed.json()["app"]["name"] == "Playground, renamed"
    assert changed.json()["app"]["appId"] == listed["appId"]

    removed = await world.client.delete("/apps/playground", headers=admin)
    assert removed.status_code == 204, removed.text
    gone = await world.client.get("/apps/playground", headers=admin)
    assert (gone.status_code, _code(gone)) == (404, "NO_SUCH_APP")


async def test_every_write_is_held_to_the_rules(world: World) -> None:
    room = _lab()["rooms"]["actions"][0]["template"]["resources"]["lab"]

    def with_room(**changes: Any) -> dict[str, Any]:
        manifest = copy.deepcopy(_lab())
        manifest["rooms"]["actions"][0]["template"]["resources"]["lab"] = {
            **room,
            **changes,
        }
        return manifest

    def with_template(template: dict[str, Any]) -> dict[str, Any]:
        manifest = copy.deepcopy(_lab())
        manifest["rooms"]["actions"][0]["template"] = template
        return manifest

    cases = {
        "a kind another app owns": (
            _with_kinds(with_room(kind="design"), ["design"]),
            409,
            "ROOM_KIND_TAKEN",
        ),
        "a store at no base URL": (
            _lab(items={"baseUrl": "ftp://lab.example.com", "types": ITEM_TYPES}),
            422,
            "INVALID_APP",
        ),
        "an item type without write": (
            _lab(
                items={
                    "baseUrl": "https://lab.example.com/store",
                    "types": [{**ITEM_TYPES[0], "accesses": ["read"]}],
                }
            ),
            422,
            "INVALID_APP",
        ),
        "a relay address that is no base URL": (
            _lab(
                items={
                    "baseUrl": "https://lab.example.com/store",
                    "types": ITEM_TYPES,
                    "relayUrl": "store.internal:8300",
                }
            ),
            422,
            "INVALID_APP",
        ),
        "an open path that is no path": (
            _lab(
                items={
                    "baseUrl": "https://lab.example.com/store",
                    "types": ITEM_TYPES,
                    "openPaths": ["publish.py"],
                }
            ),
            422,
            "INVALID_APP",
        ),
        "a self-checked path climbing out": (
            _lab(
                items={
                    "baseUrl": "https://lab.example.com/store",
                    "types": ITEM_TYPES,
                    "selfCheckedPaths": ["/v/../"],
                }
            ),
            422,
            "INVALID_APP",
        ),
        "a URL that is no base": (
            _lab(screens={"urls": ["http://lab.example.com"]}),
            422,
            "INVALID_APP",
        ),
        "an agent whose key is no slug": (
            _lab(agents=[{"key": "Lab Agent", "description": "d", "instructions": ""}]),
            422,
            "INVALID_APP",
        ),
        "a room on a messaging app": (with_room(bridge="Slack"), 422, "INVALID_APP"),
        "a kind it does not own": (with_room(kind="design"), 422, "INVALID_APP"),
        "an item of another app's store": (
            with_room(items=[{"app": "playground", "type": "design", "title": "x"}]),
            422,
            "INVALID_APP",
        ),
        "routing to an agent not in the room": (
            with_room(routing={"mode": "one_agent", "agent": "ghost"}),
            422,
            "INVALID_APP",
        ),
        "a version 1 template": (
            with_template({"room": {"name": "x", "description": "y"}}),
            422,
            "INVALID_APP",
        ),
    }
    answers = {
        why: (response.status_code, _code(response))
        for why, (manifest, _, _) in cases.items()
        for response in [await _install(world, manifest)]
    }
    assert answers == {why: (status, code) for why, (_, status, code) in cases.items()}
    listed = await world.client.get("/apps", headers=world.as_user(world.bob))
    assert [app["slug"] for app in listed.json()["apps"]] == ["playground"]


async def test_a_app_installed_through_one_process_counts_in_another_within_the_ttl(
    world: World,
) -> None:
    clock = _Clock()
    elsewhere = InstalledAppUrls(
        world.factory, enabled=True, apps_url=None, ttl_seconds=30.0, clock=clock
    )
    assert await elsewhere.urls() == ("http://localhost:5174/",)

    assert (await _install(world, _lab())).status_code == 201
    assert "https://lab.example.com/app/" in await world.apps._urls.urls()

    clock.now += 29.0
    assert await elsewhere.urls() == ("http://localhost:5174/",)
    clock.now += 2.0
    assert await elsewhere.urls() == (
        "http://localhost:5174/",
        "https://lab.example.com/app/",
    )
    assert await elsewhere.origins() == {
        "http://localhost:5174",
        "https://lab.example.com",
    }
