"""Installing apps through `/apps`, against real Postgres: who may, the
rules every write is held to, what anyone in the workspace is shown of an
app, and how soon the URLs an app is served at count in another process.
"""

from __future__ import annotations

import copy
from typing import Any

import httpx

from switch_core.apps.urls import InstalledAppUrls
from tests.switch_core.apps.conftest import World


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _lab(**overrides: Any) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "slug": "lab",
        "name": "Lab",
        "urls": ["https://lab.example.com/app/"],
        "roomKinds": ["experiment"],
        "plugins": ["design-store"],
        "settings": {"colour": "green"},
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
    }
    manifest.update(overrides)
    return manifest


def _code(response: httpx.Response) -> str:
    return str(response.json()["detail"]["code"])


async def _install(world: World, manifest: dict[str, Any]) -> httpx.Response:
    return await world.client.post(
        "/apps", json=manifest, headers=world.as_user(world.admin)
    )


async def test_anyone_in_the_workspace_sees_the_apps_and_what_their_actions_take(
    world: World,
) -> None:
    listed = await world.client.get("/apps", headers=world.as_user(world.bob))
    one = await world.client.get("/apps/playground", headers=world.as_user(world.bob))

    assert listed.status_code == 200, listed.text
    assert listed.json()["apps"] == [one.json()]
    app = one.json()
    assert {k: v for k, v in app.items() if k != "actions"} == {
        "slug": "playground",
        "name": "Design playground",
        "urls": ["http://localhost:5174/"],
        "roomKinds": ["design"],
        "plugins": ["design-store"],
        "settings": {"designerAgent": "designer"},
        "declared": True,
    }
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


async def test_an_admin_installs_changes_and_removes_an_app(world: World) -> None:
    installed = await _install(world, _lab())
    assert installed.status_code == 201, installed.text
    assert installed.json()["declared"] is False

    again = await _install(world, _lab())
    assert (again.status_code, _code(again)) == (409, "APP_EXISTS")

    changed = await world.client.put(
        "/apps/lab", json=_lab(name="Laboratory"), headers=world.as_user(world.admin)
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["name"] == "Laboratory"

    renamed = await world.client.put(
        "/apps/lab", json=_lab(slug="other"), headers=world.as_user(world.admin)
    )
    assert (renamed.status_code, _code(renamed)) == (422, "SLUG_CHANGED")

    removed = await world.client.delete("/apps/lab", headers=world.as_user(world.admin))
    assert removed.status_code == 204
    gone = await world.client.get("/apps/lab", headers=world.as_user(world.bob))
    assert (gone.status_code, _code(gone)) == (404, "NO_SUCH_APP")


async def test_only_an_admin_manages_apps(world: World) -> None:
    for response in (
        await world.client.post("/apps", json=_lab(), headers=world.as_user(world.bob)),
        await world.client.put(
            "/apps/playground", json=_lab(), headers=world.as_user(world.bob)
        ),
        await world.client.delete("/apps/playground", headers=world.as_user(world.bob)),
    ):
        assert (response.status_code, _code(response)) == (403, "NOT_AN_ADMIN")


async def test_the_app_the_configuration_installs_cannot_be_touched_here(
    world: World,
) -> None:
    playground = (
        await world.client.get("/apps/playground", headers=world.as_user(world.bob))
    ).json()
    manifest = _lab(slug="playground", roomKinds=["design"])
    answers = [
        await _install(world, manifest),
        await world.client.put(
            "/apps/playground", json=manifest, headers=world.as_user(world.admin)
        ),
        await world.client.delete(
            "/apps/playground", headers=world.as_user(world.admin)
        ),
    ]
    assert [(r.status_code, _code(r)) for r in answers] == [(409, "APP_DECLARED")] * 3
    after = await world.client.get("/apps/playground", headers=world.as_user(world.bob))
    assert after.json() == playground


async def test_every_write_is_held_to_the_rules(world: World) -> None:
    room = _lab()["actions"][0]["template"]["resources"]["lab"]

    def with_room(**changes: Any) -> dict[str, Any]:
        manifest = _lab()
        manifest["actions"] = copy.deepcopy(manifest["actions"])
        manifest["actions"][0]["template"]["resources"]["lab"] = {**room, **changes}
        return manifest

    cases = {
        "a kind another app owns": (
            {**with_room(kind="design"), "roomKinds": ["design"]},
            409,
            "ROOM_KIND_TAKEN",
        ),
        "a plugin the workspace lacks": (_lab(plugins=["nope"]), 422, "NO_SUCH_PLUGIN"),
        "a URL that is no base": (
            _lab(urls=["http://lab.example.com"]),
            422,
            "INVALID_APP",
        ),
        "a room on a messaging app": (with_room(bridge="Slack"), 422, "INVALID_APP"),
        "a kind it does not own": (with_room(kind="design"), 422, "INVALID_APP"),
        "an item of a plugin it does not name": (
            with_room(items=[{"plugin": "other", "type": "design", "title": "x"}]),
            422,
            "INVALID_APP",
        ),
        "routing to an agent not in the room": (
            with_room(routing={"mode": "one_agent", "agent": "ghost"}),
            422,
            "INVALID_APP",
        ),
        "a version 1 template": (
            {
                **_lab(),
                "actions": [
                    {
                        **_lab()["actions"][0],
                        "template": {"room": {"name": "x", "description": "y"}},
                    }
                ],
            },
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


async def test_an_app_installed_through_one_process_counts_in_another_within_the_ttl(
    world: World,
) -> None:
    clock = _Clock()
    elsewhere = InstalledAppUrls(world.factory, ttl_seconds=30.0, clock=clock)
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
