"""`/plugins`: the plug-ins installed in a workspace, and running their actions.

- `GET /plugins` and `GET /plugins/{slug}` for anyone in the workspace: each
  plug-in with its parts, its actions and the params they take, never their
  templates nor its secret.
- `POST /plugins`, `PUT /plugins/{slug}` and `DELETE /plugins/{slug}` for a
  workspace admin, with a plug-in's manifest (`plugins/bundle.py`). An
  install, or a change that gives a plug-in items it did not have, answers
  the secret its store shares with Switch, shown that once. Removing a
  plug-in removes every item it keeps from every room.
- `GET /plugins/{slug}/manifest` for an admin: the manifest as installed.
- `POST /plugins/{slug}/secret` for an admin: a new secret for its store,
  shown once; the old one stops working at once.
- `POST /plugins/{slug}/actions/{name}` for anyone in the workspace: runs the
  action's template with `params`, as `POST /rooms/from-template-document`
  runs one, and answers the rooms it made as the chat list shows them.

A plug-in whose screens Switch hosts is uploaded as a package, in versions
(`plugins/packages.py`), all for a workspace admin:

- `POST /plugins/packages`, multipart with the zip as `package` and an
  optional `note`: keeps it as the next version of the plug-in its manifest
  names, changing nothing live. 201 with the version.
- `GET /plugins/drafts`: the slugs with versions and no plug-in installed.
- `GET /plugins/{slug}/versions`: its versions, newest first, and which is
  live; also for a slug with no plug-in installed yet.
- `POST /plugins/{slug}/versions/{n}/live`: installs the plug-in from that
  version's manifest, or changes it to it, and serves that version. Answers
  as an install does, the secret shown where this made one.
- `DELETE /plugins/{slug}/versions/{n}`: a version that is not live.

A plug-in the server's configuration installs (`SWITCH_PLUGINS`) is listed
with `declared` true and can be neither installed again, changed, removed
nor given a new secret here (409 `PLUGIN_DECLARED`). Refusals are answered as
`{"detail": {"code", "message"}}`; a template run refused as
`from-template-document` refuses one.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from switch_core.agent_templates import plan_template
from switch_core.body_limit import PartTooLarge, read_part
from switch_core.bridges.agent.operations.agent_management import management_port
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.collaboration.models import ChannelInUse
from switch_core.chats.service import ChatService
from switch_core.chats.views import CamelModel, ChatSummary, chat_summaries
from switch_core.config import SwitchConfig
from switch_core.db.models import Plugin, PluginVersion, Room, User, require_tenant_id
from switch_core.gateway.auth import (
    caller_principal,
    get_current_user,
    get_tenant_is_admin,
)
from switch_core.gateway.dependencies import (
    get_config,
    get_protocol,
    get_room_yaml_service,
    get_session,
)
from switch_core.gateway.rooms import refused_run, run_as_person
from switch_core.plugins.actions import action_params
from switch_core.plugins.bundle import PluginManifest
from switch_core.plugins.files import too_large
from switch_core.plugins.manifest import PluginError
from switch_core.plugins.packages import Draft, PluginPackages, Publisher
from switch_core.plugins.service import Installed, Plugins, manifest_json
from switch_core.providers.registry import offered_provider_ids
from switch_core.rooms_yaml import RoomReader, RoomYamlService
from switch_core.template_runs import AgentsNotCreated, room_ids_of

router = APIRouter()


def get_plugins(request: Request) -> Plugins:
    return request.app.state.plugins  # type: ignore[no-any-return]


def get_plugin_packages(request: Request) -> PluginPackages:
    return request.app.state.plugin_packages  # type: ignore[no-any-return]


def get_chat_service(request: Request) -> ChatService:
    return request.app.state.chat_service  # type: ignore[no-any-return]


async def plugin_error_response(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, PluginError)
    return JSONResponse(
        status_code=exc.status,
        content={"detail": {"code": exc.code, "message": exc.message}},
    )


PluginsService = Annotated[Plugins, Depends(get_plugins)]
Packages = Annotated[PluginPackages, Depends(get_plugin_packages)]
Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]
IsAdmin = Annotated[bool, Depends(get_tenant_is_admin)]


class ActionParamView(CamelModel):
    name: str
    type: str
    # A list of agents or people rather than one.
    multiple: bool
    required: bool
    default: Any
    description: str | None


class ActionView(CamelModel):
    name: str
    title: str
    agents_may_run: bool
    params: list[ActionParamView]


class ItemTypeView(CamelModel):
    name: str
    instructions: str
    accesses: list[str]


class StoreView(CamelModel):
    """The plug-in's store: where it is and the types of item it keeps."""

    # Where people's browsers reach it: its own address, or, for a store
    # Switch keeps itself (`kept`), the kept store on the apps address.
    base_url: str | None
    kept: bool
    item_types: list[ItemTypeView]
    # Where Switch's relay reaches the store for agents, when not
    # `base_url`, and what it lets through with no pass (`plugins/relay.py`).
    relay_url: str | None
    open_paths: list[str]
    self_checked_paths: list[str]


class AgentView(CamelModel):
    key: str
    description: str
    instructions: str


class PluginView(CamelModel):
    plugin_id: str
    slug: str
    name: str
    description: str | None
    # Null for a plug-in that keeps no items.
    store: StoreView | None
    # Where its screens are served.
    urls: list[str]
    room_kinds: list[str]
    actions: list[ActionView]
    agents: list[AgentView]
    settings: dict[str, Any]
    # Installed by the server's configuration rather than by an admin here.
    declared: bool
    # Switch serves its screens from an uploaded package: `urls` is then
    # their one address, `live_version` the version served (null until one is
    # made live), and `preview_url_template` where any version is served,
    # with `{version}` for its number (null with no apps address).
    hosted: bool
    live_version: int | None
    preview_url_template: str | None
    created_at: str

    @classmethod
    def of(cls, plugin: Plugin, plugins: Plugins) -> PluginView:
        return cls(
            plugin_id=plugin.id,
            slug=plugin.slug,
            name=plugin.name,
            description=plugin.description,
            store=(
                StoreView(
                    base_url=plugin.base_url,
                    kept=plugin.kept,
                    item_types=[ItemTypeView(**entry) for entry in plugin.item_types],
                    relay_url=plugin.relay_url,
                    open_paths=list(plugin.open_paths),
                    self_checked_paths=list(plugin.self_checked_paths),
                )
                if plugin.base_url is not None
                else None
            ),
            urls=list(plugin.urls),
            room_kinds=list(plugin.room_kinds),
            actions=[
                ActionView(
                    name=action["name"],
                    title=action["title"],
                    agents_may_run=action["agentsMayRun"],
                    params=[
                        ActionParamView(**param)
                        for param in action_params(action["template"])
                    ],
                )
                for action in plugin.actions
            ],
            agents=[AgentView(**agent) for agent in plugin.agents],
            settings=dict(plugin.settings),
            declared=plugins.is_declared(plugin.slug),
            hosted=plugin.hosted,
            live_version=plugin.live_version,
            preview_url_template=plugins.preview_url_template(plugin),
            created_at=plugin.created_at.isoformat(),
        )


class PluginList(CamelModel):
    plugins: list[PluginView]


class InstalledPlugin(CamelModel):
    plugin: PluginView
    # The secret its store shares with Switch where this write made one,
    # shown this once; Switch keeps it encrypted and never shows it again.
    secret: str | None


class PublisherView(CamelModel):
    # "user" or "agent".
    kind: str
    id: str
    name: str


class VersionView(CamelModel):
    slug: str
    version: int
    note: str
    # The files of its screens, and their bytes together.
    files: int
    bytes: int
    published_by: PublisherView
    created_at: str
    live: bool
    # Where this version's screens are served, live or not; null with no
    # apps address.
    preview_url: str | None

    @classmethod
    def of(
        cls, version: PluginVersion, packages: PluginPackages, live: int | None
    ) -> VersionView:
        return cls(
            slug=version.slug,
            version=version.version,
            note=version.note,
            files=version.files,
            bytes=version.bytes,
            published_by=PublisherView(
                kind=version.published_by_kind,
                id=version.published_by_id,
                name=version.published_by_name,
            ),
            created_at=version.created_at.isoformat(),
            live=live == version.version,
            preview_url=packages.ticketed_preview_url(version),
        )


class VersionList(CamelModel):
    versions: list[VersionView]
    # Null where no version is live, or no plug-in is installed yet.
    live_version: int | None


class DraftView(CamelModel):
    slug: str
    # The name its newest version's manifest gives it.
    name: str
    versions: int
    latest: VersionView

    @classmethod
    def of(cls, draft: Draft, packages: PluginPackages) -> DraftView:
        return cls(
            slug=draft.slug,
            name=draft.name,
            versions=draft.versions,
            latest=VersionView.of(draft.latest, packages, None),
        )


class DraftList(CamelModel):
    drafts: list[DraftView]


class RunActionRequest(CamelModel):
    model_config = ConfigDict(extra="forbid")

    # The action's params by name: an agent param takes an agent's name, a
    # person param a user id, a multiple one a list of them.
    params: dict[str, Any]


class RunActionResult(CamelModel):
    rooms: list[ChatSummary]


def _require_admin(is_admin: bool) -> None:
    if not is_admin:
        raise PluginError(
            403, "NOT_AN_ADMIN", "Only a workspace admin can manage its plug-ins."
        )


async def _package_form(request: Request, max_bytes: int) -> tuple[bytes, str]:
    """The package's bytes and its note, from the multipart body. Read here
    rather than declared, so that who may upload is decided before the body
    is looked at."""
    not_a_package = PluginError(
        415,
        "NOT_A_PACKAGE",
        "Send the package as multipart/form-data: the zip as `package`, and "
        "optionally a `note`.",
    )
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise not_a_package
    try:
        form = await request.form()
    except MultiPartException as error:
        raise not_a_package from error
    except StarletteHTTPException as error:
        # A form that does not parse; a body over the limit is a 413 and
        # stays one.
        if error.status_code != 400:
            raise
        raise not_a_package from error
    package = form.get("package")
    note = form.get("note", "")
    if not isinstance(package, UploadFile) or not isinstance(note, str):
        raise not_a_package
    try:
        return await read_part(package, max_bytes), note
    except PartTooLarge as error:
        raise too_large(max_bytes) from error


async def _installed(
    session: AsyncSession, installed: Installed, plugins: Plugins
) -> InstalledPlugin:
    await session.commit()
    plugins.written()
    await session.refresh(installed.plugin)
    return InstalledPlugin(
        plugin=PluginView.of(installed.plugin, plugins), secret=installed.secret
    )


@router.get("", response_model=PluginList)
async def list_plugins(
    user: CurrentUser, session: Session, plugins: PluginsService
) -> PluginList:
    return PluginList(
        plugins=[PluginView.of(p, plugins) for p in await plugins.list_plugins(session)]
    )


@router.get("/drafts", response_model=DraftList)
async def list_drafts(
    user: CurrentUser, is_admin: IsAdmin, session: Session, packages: Packages
) -> DraftList:
    """The slugs with versions uploaded and no plug-in installed yet."""
    _require_admin(is_admin)
    return DraftList(
        drafts=[DraftView.of(d, packages) for d in await packages.drafts(session)]
    )


@router.post(
    "/packages",
    response_model=VersionView,
    status_code=201,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["package"],
                        "properties": {
                            "package": {"type": "string", "format": "binary"},
                            "note": {"type": "string"},
                        },
                    }
                }
            },
        }
    },
)
async def publish_package(
    request: Request,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    packages: Packages,
) -> VersionView:
    """Keep the package as the next version of the plug-in its manifest
    names. Nothing live changes until a version is made live. The body is
    multipart: the zip as `package`, and optionally a `note`."""
    _require_admin(is_admin)
    data, note = await _package_form(request, packages.max_bytes)
    version = await packages.publish(
        session,
        data,
        note=note,
        publisher=Publisher(kind="user", id=user.id, name=user.name),
    )
    live = await packages.live_version(session, version.slug)
    await session.commit()
    await session.refresh(version)
    return VersionView.of(version, packages, live)


@router.get("/{slug}", response_model=PluginView)
async def get_plugin(
    slug: str, user: CurrentUser, session: Session, plugins: PluginsService
) -> PluginView:
    return PluginView.of(await plugins.get(session, slug), plugins)


@router.get("/{slug}/manifest")
async def get_plugin_manifest(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
) -> dict[str, Any]:
    """The plug-in as installed, in the shape `POST` and `PUT` take, for an
    admin to change and send back."""
    _require_admin(is_admin)
    return manifest_json(await plugins.get(session, slug))


@router.post("", response_model=InstalledPlugin, status_code=201)
async def install_plugin(
    body: PluginManifest,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
) -> InstalledPlugin:
    _require_admin(is_admin)
    installed = await plugins.install(session, body, created_by=user.id)
    return await _installed(session, installed, plugins)


@router.put("/{slug}", response_model=InstalledPlugin)
async def replace_plugin(
    slug: str,
    body: PluginManifest,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
) -> InstalledPlugin:
    _require_admin(is_admin)
    installed = await plugins.replace(session, slug, body, changed_by=user.id)
    return await _installed(session, installed, plugins)


@router.post("/{slug}/secret", response_model=InstalledPlugin)
async def rotate_plugin_secret(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
) -> InstalledPlugin:
    """A new secret for the plug-in's store, shown this once. The old one
    stops working at once: passes it signed fail, and so do its notices."""
    _require_admin(is_admin)
    installed = await plugins.rotate_secret(session, slug)
    return await _installed(session, installed, plugins)


@router.delete("/{slug}", status_code=204)
async def remove_plugin(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
) -> Response:
    _require_admin(is_admin)
    await plugins.remove(session, slug)
    await session.commit()
    plugins.written()
    return Response(status_code=204)


@router.get("/{slug}/versions", response_model=VersionList)
async def list_versions(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    packages: Packages,
) -> VersionList:
    _require_admin(is_admin)
    live = await packages.live_version(session, slug)
    return VersionList(
        versions=[
            VersionView.of(version, packages, live)
            for version in await packages.versions(session, slug)
        ],
        live_version=live,
    )


@router.post("/{slug}/versions/{version}/live", response_model=InstalledPlugin)
async def make_version_live(
    slug: str,
    version: int,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> InstalledPlugin:
    """Serve this version: install the plug-in from its manifest, or change
    the installed one to it. Going back to an older version is this too."""
    _require_admin(is_admin)
    installed = await packages.make_live(session, slug, version, changed_by=user.id)
    return await _installed(session, installed, plugins)


@router.delete("/{slug}/versions/{version}", status_code=204)
async def delete_version(
    slug: str,
    version: int,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    packages: Packages,
) -> Response:
    _require_admin(is_admin)
    await packages.delete_version(session, slug, version)
    await session.commit()
    return Response(status_code=204)


@router.post("/{slug}/actions/{name}", status_code=201, response_model=None)
async def run_action(
    slug: str,
    name: str,
    body: RunActionRequest,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    rooms_yaml: Annotated[RoomYamlService, Depends(get_room_yaml_service)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> RunActionResult | JSONResponse:
    """Run the action as the caller, who is put in every room it makes.
    Answers the rooms made, as `GET /chats` lists them."""
    action = await plugins.runnable(session, slug, name)
    await session.commit()
    try:
        inputs = (
            await rooms_yaml.resolve_defaults(
                action.text,
                body.params,
                reader=RoomReader(caller_principal(user, is_admin)),
            )
            or {}
        )
        builtins = await rooms_yaml.builtins_for(
            user_id=user.id,
            name=user.name,
            email=user.email,
            text=action.text,
            inputs=inputs,
        )
        port = management_port()
        machines = (
            await port.list_machines(require_tenant_id(), user.id)
            if port is not None
            else None
        )
        plan = await asyncio.to_thread(
            plan_template,
            action.text,
            {},
            inputs,
            builtins=builtins,
            machines=machines,
            providers=offered_provider_ids(config.feature_flags),
        )
    except AgentsNotCreated as error:
        return refused_run(error)
    except ChannelInUse as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    result = await run_as_person(
        rooms_yaml,
        protocol,
        user,
        is_admin,
        plans=plan.new_agents,
        document=plan.document,
        inputs=plan.inputs or None,
        template_name=action.template_name,
        room_addressing=plan.room_addressing,
        plugin_run=action.run,
    )
    if isinstance(result, JSONResponse):
        return result
    room_ids = list(room_ids_of(result["room"]).values()) if result["room"] else []
    rooms = {
        room.id: room
        for room in await session.scalars(select(Room).where(Room.id.in_(room_ids)))
    }
    made = [rooms[room_id] for room_id in room_ids if room_id in rooms]
    return RunActionResult(
        rooms=await chat_summaries(
            session,
            made,
            viewer_id=user.id,
            can_manage={room.id: chat_service.can_manage(user, room) for room in made},
        )
    )
