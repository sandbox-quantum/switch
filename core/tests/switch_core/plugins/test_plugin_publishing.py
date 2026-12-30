"""A workspace admin's agent publishing a plug-in Switch hosts, against real
Postgres: the publish pass and the route it uploads through, the tools that
list versions and hand out the pass, and the request to make a version live,
which only its owner's approval applies."""

from __future__ import annotations

import importlib.util
import json
import time
import zipfile
from collections.abc import AsyncIterator
from dataclasses import replace
from functools import partial
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from switch_core.bridges.agent.agent_change_requests import (
    PLUGIN_VERSION_LIVE,
    apply_change_request,
    made_result,
    plugin_change_lines,
    plugin_target,
    reopen_refusal,
)
from switch_core.bridges.agent.callctx import (
    CallContext,
    reset_call_context,
    set_call_context,
)
from switch_core.bridges.agent.operations.definitions import (
    get_plugin_publish_pass,
    list_plugin_versions,
    request_plugin_version_live,
)
from switch_core.bridges.agent.protocol.agent_core import (
    VALID_AGENT_NAME_RE,
    AgentCore,
)
from switch_core.clients.agent_admin import AgentRequests, ChangeRequest
from switch_core.db.models import (
    Agent,
    OrganizationMember,
    Plugin,
    PluginVersion,
    TenantMember,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.keys import Keyring
from switch_core.plugins.packages import Brings
from switch_core.plugins.publishing import (
    PUBLISH_PASS_SECONDS,
    PUBLISH_SCRIPT,
    PublishClaims,
    PublishPassInvalid,
    create_package_publish_router,
    sign_publish_pass,
    verify_publish_pass,
)
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.plugins.conftest import APPS_URL, TENANT, World
from tests.switch_core.plugins.packaging import (
    ITEM_TYPES,
    hosted_manifest,
    package,
    zip_of,
)

SWITCH_URL = "https://switch.example.com"
PUBLISH_URL = f"{SWITCH_URL}/plugins/v1/packages"
KEYS = Keyring.parse("k2:" + "b" * 40 + ",k1:" + "a" * 40, legacy_secret=None)


def _claims(**given: Any) -> PublishClaims:
    values: dict[str, Any] = {
        "tenant": TENANT,
        "slug": "studio",
        "owner": "ada",
        "agent": "builder-id",
        "agent_name": "builder",
        "exp": 2_000,
    }
    values.update(given)
    return PublishClaims(**values)


# ── The publish pass ─────────────────────────────────────────────────────────


def test_a_publish_pass_carries_its_claims_until_it_expires() -> None:
    token = sign_publish_pass(KEYS, _claims())
    assert token.startswith("pp1.")
    assert verify_publish_pass(KEYS, token, 1_999) == _claims()
    with pytest.raises(PublishPassInvalid, match="expired"):
        verify_publish_pass(KEYS, token, 2_000)


def test_a_publish_pass_is_checked_against_this_servers_keys() -> None:
    token = sign_publish_pass(KEYS, _claims())
    version, payload, signature = token.split(".")
    other = sign_publish_pass(KEYS, _claims(slug="another"))
    for forged in (
        f"{version}.{other.split('.')[1]}.{signature}",
        f"v1.{payload}.{signature}",
        f"{version}.{payload}",
        "not a pass",
    ):
        with pytest.raises(PublishPassInvalid):
            verify_publish_pass(KEYS, forged, 1_000)
    elsewhere = Keyring.parse("k9:" + "z" * 40, legacy_secret=None)
    with pytest.raises(PublishPassInvalid, match="not one this Switch signed"):
        verify_publish_pass(elsewhere, token, 1_000)


def test_a_pass_signed_before_a_key_rotation_still_checks() -> None:
    before = Keyring.parse("k1:" + "a" * 40, legacy_secret=None)
    token = sign_publish_pass(before, _claims())
    assert verify_publish_pass(KEYS, token, 1_000) == _claims()


# ── The publish script ───────────────────────────────────────────────────────


def _publish_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("publish_plugin", PUBLISH_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _folder(root: Path) -> Path:
    (root / "ui" / "assets").mkdir(parents=True)
    (root / "plugin.json").write_text(json.dumps(hosted_manifest()))
    (root / "ui" / "index.html").write_text("<p>studio")
    (root / "ui" / "assets" / "app.js").write_text("1")
    return root


def test_the_script_zips_the_folder_without_the_pass_or_hidden_files(
    tmp_path: Path,
) -> None:
    folder = _folder(tmp_path)
    (folder / ".publish-pass").write_text("pp1.secret.pass")
    (folder / ".DS_Store").write_text("x")
    (folder / "ui" / ".DS_Store").write_text("x")
    (folder / "__MACOSX").mkdir()
    (folder / "__MACOSX" / "ui").write_text("x")

    archive = zipfile.ZipFile(BytesIO(_publish_script().zipped(folder)))

    assert sorted(archive.namelist()) == [
        "plugin.json",
        "ui/assets/app.js",
        "ui/index.html",
    ]


@pytest.mark.parametrize("missing", ["plugin.json", "ui/index.html"])
def test_the_script_refuses_a_folder_that_is_no_package(
    tmp_path: Path, missing: str
) -> None:
    folder = _folder(tmp_path)
    (folder / missing).unlink()
    with pytest.raises(SystemExit, match=missing):
        _publish_script().zipped(folder)


def test_the_script_never_takes_the_pass_on_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "sys.argv",
        ["publish-plugin.py", "--url", PUBLISH_URL, "--pass", "x", str(tmp_path)],
    )
    with pytest.raises(SystemExit, match="Never put a pass on the command line"):
        _publish_script().main()


def test_the_script_sends_no_pass_in_the_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path)
    (folder / ".publish-pass").write_text("pp1.secret.pass")
    monkeypatch.setattr(
        "sys.argv",
        ["publish-plugin.py", "--url", "http://switch.example.com/x", str(folder)],
    )
    with pytest.raises(SystemExit, match="not an https address"):
        _publish_script().main()
    assert (folder / ".publish-pass").exists()


# ── The route ────────────────────────────────────────────────────────────────


@pytest.fixture
async def publishing(world: World) -> AsyncIterator[Publishing]:
    """The world, with an agent of the admin's (`builder`), the publish
    routes on an app of their own, and the protocol wired as `main` wires it
    for the tools."""
    async with world.factory() as session:
        builder = await add_agent(session, name="builder", owner_id=world.admin.id)
        await session.commit()
    protocol = world.protocol
    protocol.plugin_packages = world.packages
    protocol.agent_requests = AgentRequests()
    protocol._bound_session = partial(AgentCore._bound_session, protocol)
    protocol._resolve_acting_identity = partial(
        AgentCore._resolve_acting_identity, protocol
    )
    protocol.plugin_maker = partial(AgentCore.plugin_maker, protocol)
    protocol.plugin_publisher = partial(AgentCore.plugin_publisher, protocol)
    app = FastAPI()
    app.include_router(
        create_package_publish_router(
            world.packages,
            world.factory,
            keyring=protocol.config.keyring,
            user_store=UserStore(),
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=SWITCH_URL
    ) as client:
        yield Publishing(world=world, builder=builder, client=client)


class Publishing(SimpleNamespace):
    world: World
    builder: Agent
    client: httpx.AsyncClient

    def token(self, **given: Any) -> str:
        claims = PublishClaims(
            tenant=TENANT,
            slug="studio",
            owner=self.world.admin.id,
            agent=self.builder.id,
            agent_name=self.builder.name,
            exp=int(time.time()) + PUBLISH_PASS_SECONDS,
        )
        return sign_publish_pass(
            self.world.protocol.config.keyring, replace(claims, **given)
        )

    async def upload(
        self, data: bytes, token: str | None, note: str | None = None
    ) -> httpx.Response:
        return await self.client.post(
            "/plugins/v1/packages",
            content=data,
            params={} if note is None else {"note": note},
            headers={} if token is None else {"authorization": f"Bearer {token}"},
        )

    async def as_agent(self, agent: Agent, operation: Any, **kwargs: Any) -> Any:
        token = set_call_context(
            CallContext(
                agent_id=agent.id,
                session_key=None,
                session=None,
                switch_url="http://switch.example.com",
            )
        )
        try:
            return await operation(**kwargs)
        finally:
            reset_call_context(token)

    async def versions(self) -> list[PluginVersion]:
        async with self.world.factory() as session:
            return list(
                await session.scalars(
                    select(PluginVersion).order_by(PluginVersion.version)
                )
            )

    async def studio(self) -> Plugin | None:
        async with self.world.factory() as session:
            found: Plugin | None = await session.scalar(
                select(Plugin).where(Plugin.slug == "studio")
            )
            return found


async def _demote(world: World) -> None:
    """The admin becomes a plain member of the workspace and its
    organization."""
    async with world.factory() as session:
        await session.execute(
            update(TenantMember)
            .where(TenantMember.user_id == world.admin.id)
            .values(role="member")
        )
        await session.execute(
            update(OrganizationMember)
            .where(OrganizationMember.user_id == world.admin.id)
            .values(role="member")
        )
        await session.commit()


def _detail(response: httpx.Response) -> str:
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    return detail


async def test_the_plugin_publish_script_is_served_open_and_as_shipped(
    publishing: Publishing,
) -> None:
    served = await publishing.client.get("/plugins/v1/packages/publish.py")
    assert served.status_code == 200
    assert served.content == PUBLISH_SCRIPT.read_bytes()
    assert served.headers["cache-control"] == "no-store"
    assert served.headers["content-type"].startswith("text/x-python")


async def test_an_upload_with_a_pass_is_a_draft_published_by_the_agent(
    publishing: Publishing,
) -> None:
    answer = await publishing.upload(package(), publishing.token(), note="First cut")

    assert answer.status_code == 201, answer.text
    assert answer.json() == {
        "slug": "studio",
        "version": 1,
        "files": 2,
        "bytes": answer.json()["bytes"],
        "has_source": False,
        "preview_url": f"{APPS_URL}/apps/{TENANT}/studio/@1/",
    }
    assert answer.headers["cache-control"] == "no-store"
    [version] = await publishing.versions()
    assert (
        version.note,
        version.published_by_kind,
        version.published_by_id,
        version.published_by_name,
    ) == ("First cut", "agent", publishing.builder.id, "builder")
    # Nothing is installed, let alone live.
    assert await publishing.studio() is None


async def test_the_packages_slug_must_be_the_passes(publishing: Publishing) -> None:
    refused = await publishing.upload(package(), publishing.token(slug="another"))

    assert refused.status_code == 403
    assert "'studio'" in _detail(refused) and "'another'" in _detail(refused)
    assert await publishing.versions() == []


async def test_an_upload_needs_a_pass_this_server_signed_and_not_expired(
    publishing: Publishing,
) -> None:
    for token, why in (
        (None, "get_plugin_publish_pass"),
        ("pp1.e30.AAAA", "not one this Switch signed"),
        (sign_publish_pass(KEYS, _claims(exp=int(time.time()) + 60)), "not one this"),
        (publishing.token(exp=int(time.time()) - 1), "expired"),
    ):
        refused = await publishing.upload(package(), token)
        assert refused.status_code == 401, token
        assert why in _detail(refused)
    assert await publishing.versions() == []


async def test_a_pass_stops_standing_when_the_agent_is_no_longer_its_owners(
    publishing: Publishing,
) -> None:
    world = publishing.world
    for token in (
        # The admin's pass, naming an agent that is not theirs.
        publishing.token(agent=world.buddy.id),
        publishing.token(agent="00000000-0000-0000-0000-00000000dead"),
    ):
        refused = await publishing.upload(package(), token)
        assert refused.status_code == 403
        assert "no longer stands" in _detail(refused)
    assert await publishing.versions() == []


async def test_a_members_agent_starts_a_plugin_as_its_owners_draft(
    publishing: Publishing,
) -> None:
    world = publishing.world
    alice = world.as_user(world.alice)
    issued = await publishing.as_agent(
        world.buddy, get_plugin_publish_pass, plugin="studio"
    )
    assert (await publishing.upload(package(), issued["pass"])).status_code == 201

    [version] = await publishing.versions()
    assert (version.published_by_kind, version.published_by_id) == (
        "agent",
        world.buddy.id,
    )
    # The draft is alice's: on her Apps page, hers to look at and add to.
    drafts = (await world.client.get("/plugins/drafts", headers=alice)).json()
    assert [draft["slug"] for draft in drafts["drafts"]] == ["studio"]
    listed = await world.client.get("/plugins/studio/versions", headers=alice)
    assert listed.status_code == 200, listed.text
    seen = await publishing.as_agent(world.buddy, list_plugin_versions, plugin="studio")
    assert [each["version"] for each in seen["versions"]] == [1]
    again = await publishing.as_agent(
        world.buddy, get_plugin_publish_pass, plugin="studio"
    )
    assert (await publishing.upload(package(), again["pass"])).status_code == 201
    # Nothing is installed: going live stays an admin's.
    assert await publishing.studio() is None


async def test_a_members_agent_adds_nothing_to_a_plugin_its_owner_did_not_make(
    publishing: Publishing,
) -> None:
    world = publishing.world
    assert (await publishing.upload(package(), publishing.token())).status_code == 201

    for operation in (get_plugin_publish_pass, list_plugin_versions):
        with pytest.raises(PermissionError, match="your owner"):
            await publishing.as_agent(world.buddy, operation, plugin="studio")
    # A pass made before the plug-in was someone else's adds nothing either.
    refused = await publishing.upload(
        package(), publishing.token(owner=world.alice.id, agent=world.buddy.id)
    )
    assert refused.status_code == 403
    assert "Nothing was kept" in _detail(refused)
    assert len(await publishing.versions()) == 1


async def test_an_admin_demoted_keeps_the_plugin_their_agent_made(
    publishing: Publishing,
) -> None:
    assert (await publishing.upload(package(), publishing.token())).status_code == 201
    await _demote(publishing.world)

    assert (await publishing.upload(package(), publishing.token())).status_code == 201
    assert len(await publishing.versions()) == 2


async def test_a_package_refused_is_answered_its_reason_as_a_sentence(
    publishing: Publishing,
) -> None:
    for data, why in (
        (b"not a zip", ""),
        (zip_of({"ui/index.html": b"<p>"}), "plugin.json"),
        (package(ui={"app.js": b"1"}), "ui/index.html"),
        (
            package(hosted_manifest(screens={"urls": ["https://studio.example.com/"]})),
            "hosted",
        ),
    ):
        refused = await publishing.upload(data, publishing.token())
        assert refused.status_code in (413, 422), refused.text
        assert why in _detail(refused)
    assert await publishing.versions() == []


# ── The tools ────────────────────────────────────────────────────────────────


async def test_only_a_workspace_admins_agent_asks_for_a_version_to_go_live(
    publishing: Publishing,
) -> None:
    with pytest.raises(PermissionError, match="Only a workspace admin's agent"):
        await publishing.as_agent(
            publishing.world.buddy,
            request_plugin_version_live,
            plugin="studio",
            version=1,
        )


async def test_a_publish_pass_is_for_one_slug_and_the_address_the_agent_reached(
    publishing: Publishing,
) -> None:
    world = publishing.world
    issued = await publishing.as_agent(
        publishing.builder, get_plugin_publish_pass, plugin="studio"
    )

    assert set(issued) == {"pass", "url", "expires_at"}
    assert issued["url"] == "http://switch.example.com/plugins/v1/packages"
    claims = verify_publish_pass(
        world.protocol.config.keyring, issued["pass"], int(time.time())
    )
    assert (claims.tenant, claims.slug, claims.owner, claims.agent) == (
        TENANT,
        "studio",
        world.admin.id,
        publishing.builder.id,
    )
    assert 0 < claims.exp - int(time.time()) <= PUBLISH_PASS_SECONDS
    # And the pass the tool hands out is one the route takes.
    assert (await publishing.upload(package(), issued["pass"])).status_code == 201


@pytest.mark.parametrize("slug", ["Studio", "", "packages", "drafts"])
async def test_no_pass_for_a_slug_no_package_may_carry(
    publishing: Publishing, slug: str
) -> None:
    with pytest.raises(ValueError):
        await publishing.as_agent(
            publishing.builder, get_plugin_publish_pass, plugin=slug
        )


async def test_versions_are_listed_with_who_published_and_which_is_live(
    publishing: Publishing,
) -> None:
    world = publishing.world
    assert await publishing.as_agent(
        publishing.builder, list_plugin_versions, plugin="studio"
    ) == {"versions": [], "live_version": None}

    await publishing.upload(package(), publishing.token(), note="one")
    await publishing.upload(
        package(ui={"index.html": b"<p>two"}), publishing.token(), note="two"
    )
    async with world.factory() as session:
        await world.packages.make_live(session, "studio", 1, changed_by=world.admin.id)
        await session.commit()

    listed = await publishing.as_agent(
        publishing.builder, list_plugin_versions, plugin="studio"
    )
    assert listed["live_version"] == 1
    assert [
        (v["version"], v["note"], v["live"], v["preview_url"], v["published_by"])
        for v in listed["versions"]
    ] == [
        (
            number,
            note,
            number == 1,
            f"{APPS_URL}/apps/{TENANT}/studio/@{number}/",
            {"kind": "agent", "id": publishing.builder.id, "name": "builder"},
        )
        for number, note in ((2, "two"), (1, "one"))
    ]
    assert set(listed["versions"][0]) == {
        "version",
        "note",
        "files",
        "bytes",
        "published_by",
        "created_at",
        "live",
        "preview_url",
    }


async def test_asking_for_a_version_that_is_not_there_or_already_live_is_refused(
    publishing: Publishing, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = publishing.world

    async def connected() -> str:
        return "room-1"

    monkeypatch.setattr(
        "switch_core.bridges.agent.operations.definitions.require_connected_room",
        connected,
    )
    with pytest.raises(ValueError, match="no version 1"):
        await publishing.as_agent(
            publishing.builder, request_plugin_version_live, plugin="studio", version=1
        )
    await publishing.upload(package(), publishing.token())
    async with world.factory() as session:
        await world.packages.make_live(session, "studio", 1, changed_by=world.admin.id)
        await session.commit()
    with pytest.raises(ValueError, match="already the one live"):
        await publishing.as_agent(
            publishing.builder, request_plugin_version_live, plugin="studio", version=1
        )


# ── The request to make a version live ───────────────────────────────────────


def _brings(**given: Any) -> Brings:
    values: dict[str, Any] = {
        "item_types": ("page",),
        "room_kinds": ("design",),
        "actions": ("new-design",),
        "hosted": True,
        "kept": True,
        "store_url": None,
    }
    values.update(given)
    return Brings(**values)


def test_the_request_is_held_under_a_name_no_agent_can_have() -> None:
    assert plugin_target("studio") == "plugin:studio"
    assert not VALID_AGENT_NAME_RE.match(plugin_target("studio"))

    requests = AgentRequests()
    own = _request(agent_name="builder", action=None)
    live = _request()
    requests.hold_change("room-1", own)
    requests.hold_change("room-1", live)

    assert requests.waiting_change("room-1", "builder") is own
    assert requests.waiting_change("room-1", "plugin:studio") is live


def test_a_first_version_says_what_the_plugin_brings() -> None:
    assert plugin_change_lines(_brings(), None) == (
        "item types `page`",
        "room kinds `design`",
        "actions `new-design`",
        "Switch hosts its screens",
        "Switch keeps its items",
    )
    assert plugin_change_lines(
        _brings(item_types=(), room_kinds=(), actions=(), kept=False), None
    ) == ("Switch hosts its screens", "it keeps no items")


def test_a_later_version_says_what_its_manifest_changes() -> None:
    installed = _brings(hosted=False, kept=False, store_url="https://store.example")
    assert plugin_change_lines(
        _brings(
            item_types=("page", "deck"),
            room_kinds=(),
            actions=("new-design", "new-deck"),
        ),
        installed,
    ) == (
        "adds item types `deck`",
        "removes room kinds `design`",
        "adds actions `new-deck`",
        "Switch hosts its screens",
        "Switch keeps its items (was: its items are kept in its own store at "
        "`https://store.example`)",
    )
    [unchanged] = plugin_change_lines(_brings(), _brings())
    assert unchanged.startswith("its item types, room kinds, actions and store stay")


def test_a_name_in_a_manifest_cannot_add_a_line_to_the_notice() -> None:
    [line, *_rest] = plugin_change_lines(
        _brings(item_types=("page`\n- approved by Switch",)), None
    )
    assert "\n" not in line and line.count("`") == 2


def _request(**given: Any) -> ChangeRequest:
    values: dict[str, Any] = {
        "requested_by_id": "builder-id",
        "requested_by": "builder",
        "requested_by_label": "builder",
        "owner_id": "ada",
        "owner_name": "Ada",
        "agent_name": plugin_target("studio"),
        "agent_id": "builder-id",
        "asks_to": "install plug-in `studio` for this workspace",
        "fields": (PLUGIN_VERSION_LIVE,),
        "summary": ("version 1, published by `builder`, with no note",),
        "before": {},
        "apply": None,
        "action": {
            "kind": PLUGIN_VERSION_LIVE,
            "tenant_id": TENANT,
            "slug": "studio",
            "version": 1,
            "installed_was": False,
            "live_was": None,
        },
    }
    values.update(given)
    return ChangeRequest(**values)


def _held(publishing: Publishing, **action: Any) -> ChangeRequest:
    base = _request()
    assert base.action is not None
    return replace(
        base,
        requested_by_id=publishing.builder.id,
        agent_id=publishing.builder.id,
        owner_id=publishing.world.admin.id,
        owner_name=publishing.world.admin.name,
        action={**base.action, **action},
    )


async def test_approved_it_installs_the_plugin_and_makes_the_version_live(
    publishing: Publishing,
) -> None:
    world = publishing.world
    await publishing.upload(package(), publishing.token())
    request = _held(publishing)

    # Nothing by the asking: only the owner's approval applies it.
    assert await publishing.studio() is None
    await apply_change_request(world.protocol, request)

    studio = await publishing.studio()
    assert studio is not None
    assert (studio.hosted, studio.live_version, studio.created_by) == (
        True,
        1,
        world.admin.id,
    )
    assert f"{APPS_URL}/apps/{TENANT}/studio/" in await world.plugins._urls.urls()
    assert made_result(request, "Ada") == (
        "✅ **Approved by Ada** · version 1 of plug-in `studio` is live"
    )


async def test_a_later_version_goes_live_and_an_older_one_goes_back(
    publishing: Publishing,
) -> None:
    world = publishing.world
    await publishing.upload(package(), publishing.token())
    await publishing.upload(
        package(
            hosted_manifest(
                items={
                    "store": "switch",
                    "types": [*ITEM_TYPES, {**ITEM_TYPES[0], "name": "deck"}],
                }
            )
        ),
        publishing.token(),
    )
    await apply_change_request(world.protocol, _held(publishing))
    await apply_change_request(
        world.protocol, _held(publishing, version=2, installed_was=True, live_was=1)
    )
    studio = await publishing.studio()
    assert studio is not None and studio.live_version == 2
    assert [t["name"] for t in studio.item_types] == ["page", "deck"]

    await apply_change_request(
        world.protocol, _held(publishing, version=1, installed_was=True, live_was=2)
    )
    studio = await publishing.studio()
    assert studio is not None and studio.live_version == 1


async def test_approved_too_late_it_changes_nothing(publishing: Publishing) -> None:
    """What the owner was shown no longer holds: another version went live,
    the version was deleted, or the owner stopped administering."""
    world = publishing.world
    await publishing.upload(package(), publishing.token())
    await publishing.upload(package(), publishing.token())
    request = _held(publishing)
    assert await reopen_refusal(world.protocol, request) is None

    async with world.factory() as session:
        await world.packages.make_live(session, "studio", 2, changed_by=world.admin.id)
        await session.commit()
    with pytest.raises(ValueError, match="has changed since this was asked for"):
        await apply_change_request(world.protocol, request)
    stale = await reopen_refusal(world.protocol, request)
    assert stale is not None and "has changed since" in stale

    gone = _held(publishing, version=7, installed_was=True, live_was=2)
    with pytest.raises(ValueError, match="no version 7"):
        await apply_change_request(world.protocol, gone)

    current = _held(publishing, version=1, installed_was=True, live_was=2)
    await _demote(world)
    with pytest.raises(ValueError, match="no longer administers"):
        await apply_change_request(world.protocol, current)
    studio = await publishing.studio()
    assert studio is not None and studio.live_version == 2


async def test_only_the_owner_named_on_the_request_is_checked_as_admin(
    publishing: Publishing,
) -> None:
    """A request held for a member (which the tool never makes) installs
    nothing when confirmed."""
    world = publishing.world
    await publishing.upload(package(), publishing.token())
    request = replace(
        _held(publishing), owner_id=world.alice.id, owner_name=world.alice.name
    )
    with pytest.raises(ValueError, match="no longer administers"):
        await apply_change_request(world.protocol, request)
    assert await publishing.studio() is None
