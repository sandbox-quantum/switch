"""`/plugins`: the plug-ins installed in a workspace, and running their actions.

Who may do what: anyone in the workspace sees the installed plug-ins and may
upload a package, which makes them the maker of the plug-in it starts. A
plug-in's managers are the workspace's admins and its maker: they see its
versions, upload more, rename it and remove it. Only an admin makes a
version live, installs a plug-in from a manifest, replaces one or gives it a
new secret, since each changes at once what everyone in the workspace gets.

- `GET /plugins` and `GET /plugins/{slug}` for anyone in the workspace: each
  plug-in with its parts, its actions and the params they take, never their
  templates nor its secret.
- `POST /plugins` and `PUT /plugins/{slug}` for an admin, with a plug-in's
  manifest (`plugins/bundle.py`). An install, or a change that gives a
  plug-in items it did not have, answers the secret its store shares with
  Switch, shown that once.
- `PATCH /plugins/{slug}` for a manager: the `name`, `description` and tile
  `color` it is shown with, which stay as versions are made live; also for
  one not installed yet.
- `PUT /plugins/{slug}/setup` for a manager, `{"values": {key: text}}`: fills
  in what the plug-in asks the workspace for, which stays as versions are
  made live. While a required one is empty the plug-in's actions are refused
  (409 `NEEDS_SETUP`).
- `PUT /plugins/{slug}/cover` for a manager, multipart with the image (PNG,
  JPEG or WebP) as `image`: its cover image. `DELETE` shows it with none.
- `DELETE /plugins/{slug}` for a manager: removes the plug-in and every item
  it keeps from every room, or, for one not installed yet, its versions.
- `GET /plugins/{slug}/manifest` for a manager: the manifest as installed.
- `GET /plugins/{slug}/cover`: its cover image, for anyone once it is
  installed and for a manager before; 404 where it has none.
- `POST /plugins/{slug}/secret` for an admin: a new secret for its store,
  shown once; the old one stops working at once.
- `POST /plugins/{slug}/actions/{name}` for anyone in the workspace: runs the
  action's template with `params`, as `POST /rooms/from-template-document`
  runs one, and answers the rooms it made as the chat list shows them.

A plug-in whose screens Switch hosts is uploaded as a package, in versions
(`plugins/packages.py`):

- `POST /plugins/packages`, multipart with the zip as `package` and an
  optional `note`: keeps it as the next version of the plug-in its manifest
  names, changing nothing live. For anyone where the manifest names a
  plug-in nobody has started, and for a manager otherwise. 201 with the
  version.
- `GET /plugins/drafts`: the slugs with versions and no plug-in installed,
  those the caller manages.
- `GET /plugins/{slug}/versions` for a manager: its versions, newest first,
  and which is live; also for a slug with no plug-in installed yet.
- `POST /plugins/{slug}/versions/{n}/live` for a manager: installs the plug-in
  from that version's manifest, or changes it to it, and serves that
  version. Answers as an install does, the secret shown where this made one.
- `DELETE /plugins/{slug}/versions/{n}` for a manager: a version that is not
  live.

Refusals are answered as `{"detail": {"code", "message"}}`; a template run
refused as `from-template-document` refuses one.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from python_multipart.exceptions import FormParserError
from sqlalchemy import func, select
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
from switch_core.db.models import (
    Plugin,
    PluginLook,
    PluginVersion,
    PublicSandbox,
    Room,
    User,
    require_tenant_id,
)
from switch_core.gateway.auth import (
    caller_principal,
    get_current_user,
    get_tenant_is_admin,
    guest_context,
)
from switch_core.gateway.dependencies import (
    get_config,
    get_protocol,
    get_room_yaml_service,
    get_session,
)
from switch_core.gateway.public_apps import (
    PublicAppConfig,
    PublicAppConfigResponse,
    dump_public_config,
    parse_public_config,
)
from switch_core.gateway.room_items import get_item_files
from switch_core.gateway.rooms import refused_run, run_as_person
from switch_core.plugins.actions import action_params
from switch_core.plugins.bundle import PluginManifest, setup_missing
from switch_core.plugins.files import too_large
from switch_core.plugins.manifest import PluginError
from switch_core.plugins.packages import (
    COVER_MAX_BYTES,
    Draft,
    PluginPackages,
    Publisher,
    Shown,
    shown,
)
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


class AboutView(CamelModel):
    """How a plug-in is shown where apps are listed."""

    how_it_works: list[str]
    color: str | None
    # Names its cover image as it is now, read at `GET /plugins/{slug}/cover`;
    # null where it has none. It changes when the image does.
    cover: str | None

    @classmethod
    def of(cls, look: Shown) -> AboutView:
        return cls(how_it_works=look.how_it_works, color=look.color, cover=look.cover)


class SetupView(CamelModel):
    """One thing a plug-in asks the workspace to fill in."""

    key: str
    # "agent" (an agent's name), "choice" (one of `options`) or "text".
    type: str
    label: str
    description: str
    required: bool
    options: list[str]
    placeholder: str | None
    # What it is filled with; empty where it is not.
    value: str

    @classmethod
    def of(
        cls, setup: list[dict[str, Any]], settings: dict[str, Any]
    ) -> list[SetupView]:
        return [
            cls(**slot, value=str(settings.get(slot["key"]) or "")) for slot in setup
        ]


class PublisherView(CamelModel):
    # "user" or "agent".
    kind: str
    id: str
    name: str


def _made_by(first: PluginVersion | None) -> PublisherView | None:
    if first is None:
        return None
    return PublisherView(
        kind=first.published_by_kind,
        id=first.published_by_id,
        name=first.published_by_name,
    )


async def _manages(
    session: AsyncSession,
    packages: PluginPackages,
    user: User,
    is_admin: bool,
    first: PluginVersion | None,
) -> bool:
    """Whether `user` is a manager of the plug-in whose oldest version is
    `first`: an admin, or the person who made it."""
    return is_admin or await packages.made_by(session, first, user.id)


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
    # Always false. Released clients require the field in this response.
    declared: bool
    # Switch serves its screens from an uploaded package: `urls` is then
    # their one address, `live_version` the version served (null until one is
    # made live), and `preview_url_template` where any version is served,
    # with `{version}` for its number (null with no apps address).
    hosted: bool
    live_version: int | None
    # True when the live version carries saved source that can be exported.
    has_source: bool
    preview_url_template: str | None
    about: AboutView
    # What it asks the workspace to fill in, and how many required ones are
    # still empty: while any is, its actions are refused.
    setup: list[SetupView]
    needs_setup: int
    # Who uploaded its first version; null for one installed from a manifest.
    made_by: PublisherView | None
    # The caller may rename it, remove it and work on its versions.
    can_manage: bool
    created_at: str

    @classmethod
    def of(
        cls,
        plugin: Plugin,
        plugins: Plugins,
        *,
        first: PluginVersion | None,
        look: PluginLook | None,
        can_manage: bool,
        has_source: bool = False,
    ) -> PluginView:
        look_now = shown(
            name=plugin.name,
            description=plugin.description,
            about=plugin.about,
            package_version=plugin.live_version,
            look=look,
        )
        return cls(
            plugin_id=plugin.id,
            slug=plugin.slug,
            name=look_now.name,
            description=look_now.description,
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
            declared=False,
            hosted=plugin.hosted,
            live_version=plugin.live_version,
            has_source=has_source,
            preview_url_template=plugins.preview_url_template(plugin),
            about=AboutView.of(look_now),
            setup=SetupView.of(plugin.setup, plugin.settings),
            needs_setup=len(setup_missing(plugin.setup, plugin.settings)),
            made_by=_made_by(first),
            can_manage=can_manage,
            created_at=plugin.created_at.isoformat(),
        )


class PluginList(CamelModel):
    plugins: list[PluginView]


class InstalledPlugin(CamelModel):
    plugin: PluginView
    # The secret its store shares with Switch where this write made one,
    # shown this once; Switch keeps it encrypted and never shows it again.
    secret: str | None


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
    has_source: bool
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
            has_source=version.has_source,
            preview_url=packages.ticketed_preview_url(version),
        )


class VersionList(CamelModel):
    versions: list[VersionView]
    # Null where no version is live, or no plug-in is installed yet.
    live_version: int | None


class DraftView(CamelModel):
    slug: str
    # The name the workspace gave it, else its newest version's manifest's.
    name: str
    description: str | None
    about: AboutView
    setup: list[SetupView]
    needs_setup: int
    made_by: PublisherView | None
    versions: int
    latest: VersionView

    @classmethod
    def of(
        cls,
        draft: Draft,
        packages: PluginPackages,
        first: PluginVersion | None,
        look: PluginLook | None,
        setup: list[dict[str, Any]],
        settings: dict[str, Any],
    ) -> DraftView:
        description = draft.latest.manifest.get("description")
        look_now = shown(
            name=draft.name,
            description=description if isinstance(description, str) else None,
            about=draft.latest.manifest.get("about"),
            package_version=draft.latest.version,
            look=look,
        )
        return cls(
            slug=draft.slug,
            name=look_now.name,
            description=look_now.description,
            about=AboutView.of(look_now),
            setup=SetupView.of(setup, settings),
            needs_setup=len(setup_missing(setup, settings)),
            made_by=_made_by(first),
            versions=draft.versions,
            latest=VersionView.of(draft.latest, packages, None),
        )


class DraftList(CamelModel):
    drafts: list[DraftView]


class PluginDetails(CamelModel):
    name: str
    # Null takes the description away.
    description: str | None
    # One of the tile colours; null for the one its package names.
    color: str | None


class SetupValues(CamelModel):
    # What to fill in, by key; an empty text empties one.
    values: dict[str, str]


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


async def _require_manager(
    session: AsyncSession,
    packages: PluginPackages,
    slug: str,
    user: User,
    is_admin: bool,
) -> None:
    first = await packages.first_version(session, slug)
    if not await _manages(session, packages, user, is_admin, first):
        raise PluginError(
            403,
            "NOT_A_MANAGER",
            "Only a workspace admin or the person who made this plug-in can do this.",
        )


async def _view(
    session: AsyncSession,
    plugin: Plugin,
    plugins: Plugins,
    packages: PluginPackages,
    user: User,
    is_admin: bool,
) -> PluginView:
    first = await packages.first_version(session, plugin.slug)
    live = (
        await packages.version(session, plugin.slug, plugin.live_version)
        if plugin.live_version is not None
        else None
    )
    return PluginView.of(
        plugin,
        plugins,
        first=first,
        look=await packages.look(session, plugin.slug),
        can_manage=await _manages(session, packages, user, is_admin, first),
        has_source=live.has_source if live is not None else False,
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
    except (MultiPartException, FormParserError) as error:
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
    session: AsyncSession,
    installed: Installed,
    plugins: Plugins,
    packages: PluginPackages,
    user: User,
    is_admin: bool,
) -> InstalledPlugin:
    await session.commit()
    plugins.written()
    await session.refresh(installed.plugin)
    return InstalledPlugin(
        plugin=await _view(
            session, installed.plugin, plugins, packages, user, is_admin
        ),
        secret=installed.secret,
    )


@router.get("", response_model=PluginList)
async def list_plugins(
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> PluginList:
    return PluginList(
        plugins=[
            await _view(session, p, plugins, packages, user, is_admin)
            for p in await plugins.list_plugins(session)
        ]
    )


@router.get("/drafts", response_model=DraftList)
async def list_drafts(
    user: CurrentUser, is_admin: IsAdmin, session: Session, packages: Packages
) -> DraftList:
    """The slugs with versions uploaded and no plug-in installed yet, those
    the caller manages: all of them for an admin, their own for anyone else."""
    drafts: list[DraftView] = []
    looks = await packages.looks(session)
    for draft in await packages.drafts(session):
        first = await packages.first_version(session, draft.slug)
        if await _manages(session, packages, user, is_admin, first):
            setup, settings = await packages.setup_of(session, draft.slug)
            drafts.append(
                DraftView.of(
                    draft, packages, first, looks.get(draft.slug), setup, settings
                )
            )
    return DraftList(drafts=drafts)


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
    data, note = await _package_form(request, packages.max_bytes)
    version = await packages.publish(
        session,
        data,
        note=note,
        publisher=Publisher(kind="user", id=user.id, name=user.name),
    )
    live = await packages.live_version(session, version.slug)
    if not is_admin:
        # Nothing is committed yet, so a refusal here keeps nothing.
        try:
            await packages.require_maker(session, version, user.id)
        except PluginError:
            await packages.cleanup_uncommitted_source(version)
            raise
    await session.commit()
    await session.refresh(version)
    return VersionView.of(version, packages, live)


@router.get("/{slug}", response_model=PluginView)
async def get_plugin(
    slug: str,
    request: Request,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> PluginView:
    if user.sandbox_id is not None:
        guest = guest_context(request)
        if guest is None or guest[1] != slug:
            raise HTTPException(
                status_code=403,
                detail="Guest sessions can only access their own public app.",
            )
    return await _view(
        session, await plugins.get(session, slug), plugins, packages, user, is_admin
    )


@router.get("/{slug}/public", response_model=PublicAppConfigResponse)
async def get_plugin_public_config(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
) -> PublicAppConfigResponse:
    """Read this plug-in's public visitor sandbox configuration (workspace admin)."""
    _require_admin(is_admin)
    plugin = await plugins.get(session, slug)
    pub = parse_public_config(plugin.public_config)
    return PublicAppConfigResponse(
        tenant_id=require_tenant_id(),
        slug=plugin.slug,
        name=plugin.name,
        enabled=pub.enabled,
        allowed_origins=pub.allowed_origins,
        allowed_agents=pub.allowed_agents,
        allowed_actions=pub.allowed_actions,
        max_rooms_per_sandbox=pub.max_rooms_per_sandbox,
        max_guests_per_sandbox=pub.max_guests_per_sandbox,
        ttl_hours=pub.ttl_hours,
    )


@router.put("/{slug}/public", response_model=PublicAppConfigResponse)
async def put_plugin_public_config(
    slug: str,
    body: PublicAppConfig,
    request: Request,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
) -> PublicAppConfigResponse:
    """Configure public no-login visitor access and sandbox policy for this plug-in."""
    _require_admin(is_admin)
    plugin = await plugins.get(session, slug)
    plugin.public_config = dump_public_config(body)
    await session.commit()
    origins_cache = getattr(request.app.state, "public_app_origins", None)
    if origins_cache is not None:
        origins_cache.forget()
    return PublicAppConfigResponse(
        tenant_id=require_tenant_id(),
        slug=plugin.slug,
        name=plugin.name,
        enabled=body.enabled,
        allowed_origins=body.allowed_origins,
        allowed_agents=body.allowed_agents,
        allowed_actions=body.allowed_actions,
        max_rooms_per_sandbox=body.max_rooms_per_sandbox,
        max_guests_per_sandbox=body.max_guests_per_sandbox,
        ttl_hours=body.ttl_hours,
    )


@router.get("/{slug}/cover", response_model=None)
async def get_plugin_cover(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> Response:
    """The plug-in's cover image. One not installed yet shows it to its
    managers only."""
    if await plugins.find(session, slug) is None:
        await _require_manager(session, packages, slug, user, is_admin)
    cover = await packages.cover(session, slug)
    if cover is None:
        raise PluginError(404, "NO_COVER", f"Plug-in {slug!r} has no cover image.")
    return Response(
        content=cover.data,
        media_type=cover.content_type,
        headers={
            "Cache-Control": "private, no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/{slug}/manifest")
async def get_plugin_manifest(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> dict[str, Any]:
    """The plug-in as installed, in the shape `POST` and `PUT` take."""
    await _require_manager(session, packages, slug, user, is_admin)
    return manifest_json(await plugins.get(session, slug))


@router.post("", response_model=InstalledPlugin, status_code=201)
async def install_plugin(
    body: PluginManifest,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> InstalledPlugin:
    _require_admin(is_admin)
    installed = await plugins.install(session, body, created_by=user.id)
    return await _installed(session, installed, plugins, packages, user, is_admin)


@router.put("/{slug}", response_model=InstalledPlugin)
async def replace_plugin(
    slug: str,
    body: PluginManifest,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> InstalledPlugin:
    _require_admin(is_admin)
    installed = await plugins.replace(session, slug, body, changed_by=user.id)
    await packages.follow_manifest(session, slug)
    await packages.keep_choices(session, installed.plugin)
    return await _installed(session, installed, plugins, packages, user, is_admin)


@router.patch("/{slug}", status_code=204)
async def change_plugin_details(
    slug: str,
    body: PluginDetails,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> Response:
    """Change the name, the description and the tile colour the plug-in is
    shown with; everything else about it stays, and they stay as versions are
    made live. Also for one not installed yet."""
    await _require_manager(session, packages, slug, user, is_admin)
    await packages.change_look(
        session,
        slug,
        name=body.name,
        description=body.description,
        color=body.color,
    )
    await session.commit()
    plugins.written()
    return Response(status_code=204)


@router.put("/{slug}/setup", status_code=204)
async def fill_plugin_setup(
    slug: str,
    body: SetupValues,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> Response:
    """Fill in what the plug-in asks the workspace for. Also for one not
    installed yet, which starts with it once a version is live."""
    await _require_manager(session, packages, slug, user, is_admin)
    await packages.fill_setup(session, slug, body.values)
    await session.commit()
    plugins.written()
    return Response(status_code=204)


@router.put(
    "/{slug}/cover",
    status_code=204,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["image"],
                        "properties": {"image": {"type": "string", "format": "binary"}},
                    }
                }
            },
        }
    },
)
async def put_plugin_cover(
    slug: str,
    request: Request,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    packages: Packages,
) -> Response:
    """Give the plug-in a cover image: a PNG, a JPEG or a WebP, sent as the
    multipart part `image`."""
    await _require_manager(session, packages, slug, user, is_admin)
    not_an_image = PluginError(
        415,
        "NOT_AN_IMAGE",
        "Send the cover image as multipart/form-data, as the part `image`.",
    )
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise not_an_image
    try:
        form = await request.form()
    except (MultiPartException, FormParserError) as error:
        raise not_an_image from error
    except StarletteHTTPException as error:
        if error.status_code != 400:
            raise
        raise not_an_image from error
    image = form.get("image")
    if not isinstance(image, UploadFile):
        raise not_an_image
    try:
        data = await read_part(image, COVER_MAX_BYTES)
    except PartTooLarge as error:
        raise PluginError(
            413,
            "COVER_TOO_LARGE",
            f"A cover image is at most {COVER_MAX_BYTES // (1024 * 1024)} MB.",
        ) from error
    await packages.set_cover(session, slug, data)
    await session.commit()
    return Response(status_code=204)


@router.delete("/{slug}/cover", status_code=204)
async def remove_plugin_cover(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    packages: Packages,
) -> Response:
    """Show the plug-in with no cover image: its tile's colour instead."""
    await _require_manager(session, packages, slug, user, is_admin)
    await packages.remove_cover(session, slug)
    await session.commit()
    return Response(status_code=204)


@router.post("/{slug}/secret", response_model=InstalledPlugin)
async def rotate_plugin_secret(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> InstalledPlugin:
    """A new secret for the plug-in's store, shown this once. The old one
    stops working at once: passes it signed fail, and so do its notices."""
    _require_admin(is_admin)
    installed = await plugins.rotate_secret(session, slug)
    return await _installed(session, installed, plugins, packages, user, is_admin)


@router.delete("/{slug}", status_code=204)
async def remove_plugin(
    slug: str,
    request: Request,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> Response:
    """Remove the plug-in; one not installed yet loses its versions."""
    installed = await plugins.find(session, slug)
    await _require_manager(session, packages, slug, user, is_admin)
    if installed is None:
        await packages.discard(session, slug)
    else:
        await plugins.remove(session, slug)
    await session.commit()
    plugins.written()
    await get_item_files(request).delete_queued_objects(require_tenant_id())
    return Response(status_code=204)


@router.get("/{slug}/versions", response_model=VersionList)
async def list_versions(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    packages: Packages,
) -> VersionList:
    await _require_manager(session, packages, slug, user, is_admin)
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
    version: Annotated[int, Path(ge=1, le=2_147_483_647)],
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> InstalledPlugin:
    """Serve this version: install the plug-in from its manifest, or change
    the installed one to it. Going back to an older version is this too."""
    await _require_manager(session, packages, slug, user, is_admin)
    installed = await packages.make_live(session, slug, version, changed_by=user.id)
    return await _installed(session, installed, plugins, packages, user, is_admin)


@router.get("/{slug}/export", response_model=None)
async def export_plugin_source(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> Response:
    """Export the plug-in's live (or latest draft) version with its saved
    source as a studio-ready zip. One not installed yet is restricted to its
    managers."""
    if await plugins.find(session, slug) is None:
        await _require_manager(session, packages, slug, user, is_admin)
    ver, archive = await packages.export_source(session, slug)
    return Response(
        content=archive,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{slug}-v{ver.version}.zip"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/{slug}/versions/{version}/export", response_model=None)
async def export_version_source(
    slug: str,
    version: Annotated[int, Path(ge=1, le=2_147_483_647)],
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    plugins: PluginsService,
    packages: Packages,
) -> Response:
    """Export a specific version of a hosted plug-in with its saved source as
    a studio-ready zip. Non-live versions are restricted to managers."""
    installed = await plugins.find(session, slug)
    if installed is None or installed.live_version != version:
        await _require_manager(session, packages, slug, user, is_admin)
    ver, archive = await packages.export_source(session, slug, version)
    return Response(
        content=archive,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{slug}-v{ver.version}.zip"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/{slug}/versions/{version}", status_code=204)
async def delete_version(
    slug: str,
    version: Annotated[int, Path(ge=1, le=2_147_483_647)],
    request: Request,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    packages: Packages,
) -> Response:
    await _require_manager(session, packages, slug, user, is_admin)
    await packages.delete_version(session, slug, version)
    await session.commit()
    await get_item_files(request).delete_queued_objects(require_tenant_id())
    return Response(status_code=204)


@router.post("/{slug}/actions/{name}", status_code=201, response_model=None)
async def run_action(
    slug: str,
    name: str,
    body: RunActionRequest,
    request: Request,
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
    if user.sandbox_id is not None:
        guest = guest_context(request)
        if guest is None or guest[1] != slug or name not in guest[2].allowed_actions:
            raise HTTPException(
                status_code=403,
                detail="This action is not allowed in guest mode.",
            )
        sandbox = await session.get(
            PublicSandbox, (require_tenant_id(), user.sandbox_id)
        )
        if sandbox is None:
            raise HTTPException(status_code=401, detail="Guest sandbox expired.")
        active_rooms = int(
            await session.scalar(
                select(func.count(Room.id)).where(
                    Room.sandbox_id == user.sandbox_id,
                    Room.archived_at.is_(None),
                )
            )
            or 0
        )
        if active_rooms >= sandbox.max_rooms:
            raise HTTPException(
                status_code=429,
                detail=f"Sandbox room limit ({sandbox.max_rooms}) reached.",
            )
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
    if user.sandbox_id is not None and made:
        for room in made:
            room.sandbox_id = user.sandbox_id
        await session.commit()
    return RunActionResult(
        rooms=await chat_summaries(
            session,
            made,
            viewer_id=user.id,
            can_manage={room.id: chat_service.can_manage(user, room) for room in made},
        )
    )
