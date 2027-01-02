"""`/apps`: the apps installed in a workspace, and running their actions.

Who may do what: anyone in the workspace sees the installed apps and may
upload a package, which makes them the maker of the app it starts. A
app's managers are the workspace's admins and its maker: they see its
versions, upload more, rename it and remove it. Only an admin makes a
version live, installs a app from a manifest, replaces one or gives it a
new secret, since each changes at once what everyone in the workspace gets.

- `GET /apps` and `GET /apps/{slug}` for anyone in the workspace: each
  app with its parts, its actions and the params they take, never their
  templates nor its secret.
- `POST /apps` and `PUT /apps/{slug}` for an admin, with a app's
  manifest (`apps/bundle.py`). An install, or a change that gives a
  app items it did not have, answers the secret its store shares with
  Switch, shown that once.
- `PATCH /apps/{slug}` for a manager: the `name`, `description` and tile
  `color` it is shown with, which stay as versions are made live; also for
  one not installed yet.
- `PUT /apps/{slug}/setup` for a manager, `{"values": {key: text}}`: fills
  in what the app asks the workspace for, which stays as versions are
  made live. While a required one is empty the app's actions are refused
  (409 `NEEDS_SETUP`).
- `PUT /apps/{slug}/cover` for a manager, multipart with the image (PNG,
  JPEG or WebP) as `image`: its cover image. `DELETE` shows it with none.
- `DELETE /apps/{slug}` for a manager: removes the app and every item
  it keeps from every room, or, for one not installed yet, its versions.
- `GET /apps/{slug}/manifest` for a manager: the manifest as installed.
- `GET /apps/{slug}/cover`: its cover image, for anyone once it is
  installed and for a manager before; 404 where it has none.
- `POST /apps/{slug}/secret` for an admin: a new secret for its store,
  shown once; the old one stops working at once.
- `POST /apps/{slug}/actions/{name}` for anyone in the workspace: runs the
  action's template with `params`, as `POST /rooms/from-template-document`
  runs one, and answers the rooms it made as the chat list shows them.

A app whose screens Switch hosts is uploaded as a package, in versions
(`apps/packages.py`):

- `POST /apps/packages`, multipart with the zip as `package` and an
  optional `note`: keeps it as the next version of the app its manifest
  names, changing nothing live. For anyone where the manifest names a
  app nobody has started, and for a manager otherwise. 201 with the
  version.
- `GET /apps/drafts`: the slugs with versions and no app installed,
  those the caller manages.
- `GET /apps/{slug}/versions` for a manager: its versions, newest first,
  and which is live; also for a slug with no app installed yet.
- `POST /apps/{slug}/versions/{n}/live` for a manager: installs the app
  from that version's manifest, or changes it to it, and serves that
  version. Answers as an install does, the secret shown where this made one.
- `DELETE /apps/{slug}/versions/{n}` for a manager: a version that is not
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
from switch_core.apps.actions import action_params
from switch_core.apps.bundle import AppManifest, setup_missing
from switch_core.apps.files import too_large
from switch_core.apps.manifest import AppError
from switch_core.apps.official_catalog import (
    ensure_workspace_official_apps,
    hide_official_app,
    list_hidden_official_apps,
    restore_official_app,
)
from switch_core.apps.packages import (
    COVER_MAX_BYTES,
    AppPackages,
    Draft,
    Publisher,
    Shown,
    shown,
)
from switch_core.apps.service import Apps, Installed, manifest_json
from switch_core.body_limit import PartTooLarge, read_part
from switch_core.bridges.agent.operations.agent_management import management_port
from switch_core.bridges.agent.protocol.agent_core import (
    AgentCore,
    AgentExistsError,
)
from switch_core.bridges.agent.protocol.agent_management import (
    AgentManagementRefused,
    NewManagedAgent,
)
from switch_core.bridges.agent.protocol.types import IntegrationProfile
from switch_core.bridges.collaboration.models import ChannelInUse
from switch_core.chats.service import ChatService
from switch_core.chats.views import CamelModel, ChatSummary, chat_summaries
from switch_core.config import SwitchConfig
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import (
    Agent,
    App,
    AppLook,
    AppVersion,
    PublicSandbox,
    Room,
    User,
    require_tenant_id,
)
from switch_core.feature_flags import public_apps_enabled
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
from switch_core.providers.registry import offered_provider_ids
from switch_core.rooms_yaml import RoomReader, RoomYamlService
from switch_core.template_runs import AgentsNotCreated, room_ids_of
from switch_core.tenant_context import current_tenant_id


async def _require_workspace_apps_enabled(
    request: Request,
    _user: Annotated[User, Depends(get_current_user)],
) -> None:
    gate = getattr(request.app.state, "apps_access", None)
    tenant_id = current_tenant_id()
    if gate is not None and tenant_id is not None:
        if not await gate.is_enabled(tenant_id):
            raise AppError(
                403,
                "APPS_DISABLED_FOR_WORKSPACE",
                "Apps is not enabled for this workspace.",
            )


router = APIRouter(dependencies=[Depends(_require_workspace_apps_enabled)])


def get_apps(request: Request) -> Apps:
    return request.app.state.apps  # type: ignore[no-any-return]


def get_app_packages(request: Request) -> AppPackages:
    return request.app.state.app_packages  # type: ignore[no-any-return]


def get_chat_service(request: Request) -> ChatService:
    return request.app.state.chat_service  # type: ignore[no-any-return]


async def app_error_response(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)
    return JSONResponse(
        status_code=exc.status,
        content={"detail": {"code": exc.code, "message": exc.message}},
    )


AppsService = Annotated[Apps, Depends(get_apps)]
Packages = Annotated[AppPackages, Depends(get_app_packages)]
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
    """The app's store: where it is and the types of item it keeps."""

    # Where people's browsers reach it: its own address, or, for a store
    # Switch keeps itself (`kept`), the kept store on the apps address.
    base_url: str | None
    kept: bool
    item_types: list[ItemTypeView]
    # Where Switch's relay reaches the store for agents, when not
    # `base_url`, and what it lets through with no pass (`apps/relay.py`).
    relay_url: str | None
    open_paths: list[str]
    self_checked_paths: list[str]


class AgentView(CamelModel):
    key: str
    description: str
    instructions: str


class AboutView(CamelModel):
    """How a app is shown where apps are listed."""

    how_it_works: list[str]
    color: str | None
    # Names its cover image as it is now, read at `GET /apps/{slug}/cover`;
    # null where it has none. It changes when the image does.
    cover: str | None

    @classmethod
    def of(cls, look: Shown) -> AboutView:
        return cls(how_it_works=look.how_it_works, color=look.color, cover=look.cover)


class SetupView(CamelModel):
    """One thing a app asks the workspace to fill in."""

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
    # For type == "agent": links to manifest `agents[]` entry + live status.
    agent_key: str | None = None
    auto_invite: bool = False
    agent_status: str | None = None

    @classmethod
    def of(
        cls,
        setup: list[dict[str, Any]],
        settings: dict[str, Any],
        *,
        agent_statuses: dict[str, str] | None = None,
    ) -> list[SetupView]:
        out: list[SetupView] = []
        for slot in setup:
            value = str(settings.get(slot["key"]) or "")
            status: str | None = None
            if slot.get("type") == "agent" and value and agent_statuses is not None:
                status = agent_statuses.get(value, "missing")
            out.append(
                cls(
                    key=slot["key"],
                    type=slot["type"],
                    label=slot["label"],
                    description=slot["description"],
                    required=bool(slot.get("required", False)),
                    options=list(slot.get("options") or []),
                    placeholder=slot.get("placeholder"),
                    value=value,
                    agent_key=slot.get("agentKey"),
                    auto_invite=bool(slot.get("autoInvite", False)),
                    agent_status=status,
                )
            )
        return out


async def _workspace_agent_statuses(
    session: AsyncSession, protocol: AgentCore | None
) -> dict[str, str]:
    """Map agent name -> 'online' | 'offline' for agents in the bound workspace."""
    if protocol is None:
        return {}
    rows = (await session.execute(select(Agent.id, Agent.name))).all()
    connections = getattr(protocol, "connections", None)
    live_fn = getattr(connections, "live_agents", None)
    live: set[str] = (
        live_fn([agent_id for agent_id, _ in rows]) if callable(live_fn) else set()
    )
    return {
        name: ("online" if agent_id in live else "offline") for agent_id, name in rows
    }


class PublisherView(CamelModel):
    # "user" or "agent".
    kind: str
    id: str
    name: str


def _made_by(first: AppVersion | None) -> PublisherView | None:
    if first is None:
        return None
    return PublisherView(
        kind=first.published_by_kind,
        id=first.published_by_id,
        name=first.published_by_name,
    )


async def _manages(
    session: AsyncSession,
    packages: AppPackages,
    user: User,
    is_admin: bool,
    first: AppVersion | None,
) -> bool:
    """Whether `user` is a manager of the app whose oldest version is
    `first`: an admin, or the person who made it."""
    return is_admin or await packages.made_by(session, first, user.id)


class AppView(CamelModel):
    app_id: str
    slug: str
    name: str
    description: str | None
    # Null for a app that keeps no items.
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
    # Official catalog metadata & per-app visibility / operator kill-switch.
    official: bool = False
    official_slug: str | None = None
    official_pinned_version: int | None = None
    visibility: str = "workspace"
    disabled_by_operator: bool = False
    created_at: str

    @classmethod
    def of(
        cls,
        app: App,
        apps: Apps,
        *,
        first: AppVersion | None,
        look: AppLook | None,
        can_manage: bool,
        has_source: bool = False,
        agent_statuses: dict[str, str] | None = None,
    ) -> AppView:
        look_now = shown(
            name=app.name,
            description=app.description,
            about=app.about,
            package_version=app.live_version,
            look=look,
        )
        return cls(
            app_id=app.id,
            slug=app.slug,
            name=look_now.name,
            description=look_now.description,
            store=(
                StoreView(
                    base_url=app.base_url,
                    kept=app.kept,
                    item_types=[ItemTypeView(**entry) for entry in app.item_types],
                    relay_url=app.relay_url,
                    open_paths=list(app.open_paths),
                    self_checked_paths=list(app.self_checked_paths),
                )
                if app.base_url is not None
                else None
            ),
            urls=list(app.urls),
            room_kinds=list(app.room_kinds),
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
                for action in app.actions
            ],
            agents=[AgentView(**agent) for agent in app.agents],
            settings=dict(app.settings),
            declared=False,
            hosted=app.hosted,
            live_version=app.live_version,
            has_source=has_source,
            preview_url_template=apps.preview_url_template(app),
            about=AboutView.of(look_now),
            setup=SetupView.of(
                app.setup, app.settings, agent_statuses=agent_statuses
            ),
            needs_setup=len(setup_missing(app.setup, app.settings)),
            made_by=_made_by(first),
            can_manage=can_manage,
            official=app.official_slug is not None,
            official_slug=app.official_slug,
            official_pinned_version=app.official_pinned_version,
            visibility=app.visibility,
            disabled_by_operator=app.disabled_by_operator,
            created_at=app.created_at.isoformat(),
        )


class AppList(CamelModel):
    apps: list[AppView]


class InstalledApp(CamelModel):
    app: AppView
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
        cls,
        version: AppVersion,
        packages: AppPackages,
        live: int | None,
        *,
        include_ticket: bool = True,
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
            preview_url=(
                packages.ticketed_preview_url(version)
                if include_ticket
                else packages.preview_url(version)
            ),
        )


class VersionList(CamelModel):
    versions: list[VersionView]
    # Null where no version is live, or no app is installed yet.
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
        packages: AppPackages,
        first: AppVersion | None,
        look: AppLook | None,
        setup: list[dict[str, Any]],
        settings: dict[str, Any],
        include_ticket: bool = True,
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
            latest=VersionView.of(
                draft.latest, packages, None, include_ticket=include_ticket
            ),
        )


class DraftList(CamelModel):
    drafts: list[DraftView]


class AppDetails(CamelModel):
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
        raise AppError(
            403, "NOT_AN_ADMIN", "Only a workspace admin can manage its apps."
        )


async def _require_manager(
    session: AsyncSession,
    packages: AppPackages,
    slug: str,
    user: User,
    is_admin: bool,
) -> None:
    first = await packages.first_version(session, slug)
    if not await _manages(session, packages, user, is_admin, first):
        raise AppError(
            403,
            "NOT_A_MANAGER",
            "Only a workspace admin or the person who made this app can do this.",
        )


class VisibilityUpdate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    visibility: str


class OfficialPinUpdate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    pinned: bool


class HiddenOfficialAppView(CamelModel):
    slug: str
    name: str
    description: str | None
    hidden_at: str


class HiddenOfficialAppList(CamelModel):
    apps: list[HiddenOfficialAppView]


class CreateSetupAgentRequest(CamelModel):
    model_config = ConfigDict(extra="forbid")

    setup_key: str
    name: str | None = None
    machine: str | None = None
    provider: str | None = None
    model: str | None = None


class CreateSetupAgentResponse(CamelModel):
    agent_id: str
    agent_name: str
    managed: bool
    api_key: str | None = None


async def _view(
    session: AsyncSession,
    app: App,
    apps: Apps,
    packages: AppPackages,
    user: User,
    is_admin: bool,
    *,
    protocol: AgentCore | None = None,
) -> AppView:
    first = await packages.first_version(session, app.slug)
    live = (
        await packages.version(session, app.slug, app.live_version)
        if app.live_version is not None
        else None
    )
    statuses = await _workspace_agent_statuses(session, protocol)
    return AppView.of(
        app,
        apps,
        first=first,
        look=await packages.look(session, app.slug),
        can_manage=await _manages(session, packages, user, is_admin, first),
        has_source=live.has_source if live is not None else False,
        agent_statuses=statuses or None,
    )


async def _package_form(request: Request, max_bytes: int) -> tuple[bytes, str]:
    """The package's bytes and its note, from the multipart body. Read here
    rather than declared, so that who may upload is decided before the body
    is looked at."""
    not_a_package = AppError(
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
    apps: Apps,
    packages: AppPackages,
    user: User,
    is_admin: bool,
) -> InstalledApp:
    await session.commit()
    apps.written()
    await session.refresh(installed.app)
    return InstalledApp(
        app=await _view(
            session, installed.app, apps, packages, user, is_admin
        ),
        secret=installed.secret,
    )


@router.get("", response_model=AppList)
async def list_apps(
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> AppList:
    await ensure_workspace_official_apps(
        session,
        apps=apps,
        packages=packages,
        keyring=getattr(config, "keyring", None),
        apps_url=getattr(config, "apps_url", None),
    )
    all_apps = await apps.list_apps(session)
    visible = [
        p
        for p in all_apps
        if is_admin or p.visibility != "admins"
    ]
    if not visible:
        return AppList(apps=[])
    slugs = [p.slug for p in visible]
    looks = await packages.looks(session)
    firsts = await packages.first_versions_for_slugs(session, slugs)
    live_pairs = [
        (p.slug, p.live_version)
        for p in visible
        if p.live_version is not None
    ]
    sourced = await packages.versions_with_source(session, live_pairs)
    agent_statuses = await _workspace_agent_statuses(session, protocol)
    views: list[AppView] = []
    for p in visible:
        first = firsts.get(p.slug)
        can_manage = await _manages(session, packages, user, is_admin, first)
        has_source = (
            (p.slug, p.live_version) in sourced
            if p.live_version is not None
            else False
        )
        views.append(
            AppView.of(
                p,
                apps,
                first=first,
                look=looks.get(p.slug),
                can_manage=can_manage,
                has_source=has_source,
                agent_statuses=agent_statuses,
            )
        )
    return AppList(apps=views)


@router.get("/official/hidden", response_model=HiddenOfficialAppList)
async def get_hidden_official_apps(
    _user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
) -> HiddenOfficialAppList:
    """Official catalog apps hidden from this workspace (workspace admins only)."""
    _require_admin(is_admin)
    items = await list_hidden_official_apps(session)
    return HiddenOfficialAppList(
        apps=[
            HiddenOfficialAppView(
                slug=item["slug"],
                name=item["name"],
                description=item["description"],
                hidden_at=item["hiddenAt"],
            )
            for item in items
        ]
    )


@router.get("/drafts", response_model=DraftList)
async def list_drafts(
    user: CurrentUser, is_admin: IsAdmin, session: Session, packages: Packages
) -> DraftList:
    """The slugs with versions uploaded and no app installed yet, those
    the caller manages: all of them for an admin, their own for anyone else."""
    drafts: list[DraftView] = []
    raw_drafts = await packages.drafts(session)
    looks = await packages.looks(session)
    firsts = await packages.first_versions_for_slugs(
        session, [d.slug for d in raw_drafts]
    )
    for draft in raw_drafts:
        first = firsts.get(draft.slug)
        if await _manages(session, packages, user, is_admin, first):
            setup, settings = await packages.setup_of(session, draft.slug)
            drafts.append(
                DraftView.of(
                    draft,
                    packages,
                    first,
                    looks.get(draft.slug),
                    setup,
                    settings,
                    include_ticket=is_admin,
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
    """Keep the package as the next version of the app its manifest
    names. Nothing live changes until a version is made live. The body is
    multipart: the zip as `package`, and optionally a `note`."""
    data, note = await _package_form(request, packages.max_bytes)

    async def _check_slug(slug: str) -> None:
        if not is_admin:
            await packages.require_can_publish_slug(session, slug, user.id)

    version = await packages.publish(
        session,
        data,
        note=note,
        publisher=Publisher(kind="user", id=user.id, name=user.name),
        authorize_slug=_check_slug,
    )
    live = await packages.live_version(session, version.slug)
    await session.commit()
    await session.refresh(version)
    return VersionView.of(version, packages, live, include_ticket=is_admin)


@router.get("/{slug}", response_model=AppView)
async def get_app(
    slug: str,
    request: Request,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> AppView:
    if user.sandbox_id is not None:
        guest = guest_context(request)
        if guest is None or guest[1] != slug:
            raise HTTPException(
                status_code=403,
                detail="Guest sessions can only access their own public app.",
            )
    app = await apps.get(session, slug)
    if app.visibility == "admins" and not is_admin:
        raise AppError(
            403,
            "APP_ADMINS_ONLY",
            "This app is restricted to workspace admins.",
        )
    return await _view(session, app, apps, packages, user, is_admin, protocol=protocol)


@router.put("/{slug}/visibility", response_model=AppView)
async def set_app_visibility(
    slug: str,
    body: VisibilityUpdate,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> AppView:
    """Restrict who in the workspace can see and open this app (`workspace` or `admins`)."""
    _require_admin(is_admin)
    if body.visibility not in ("workspace", "admins"):
        raise AppError(
            422,
            "INVALID_VISIBILITY",
            "Visibility must be 'workspace' or 'admins'.",
        )
    app = await apps.get(session, slug)
    previous = app.visibility
    app.visibility = body.visibility
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_VISIBILITY_CHANGED,
        target_type="app",
        target_id=slug,
        details={"from": previous, "to": body.visibility},
    )
    await session.commit()
    return await _view(session, app, apps, packages, user, is_admin, protocol=protocol)


@router.put("/{slug}/official-pin", response_model=AppView)
async def set_official_app_pin(
    slug: str,
    body: OfficialPinUpdate,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> AppView:
    """Pin an official app to its current live version or resume auto-updates."""
    _require_admin(is_admin)
    app = await apps.get(session, slug)
    if app.official_slug is None:
        raise AppError(
            400,
            "NOT_OFFICIAL_APP",
            "Only official Switch apps can be pinned or unpinned.",
        )
    app.official_pinned_version = app.live_version if body.pinned else None
    await session.commit()
    return await _view(session, app, apps, packages, user, is_admin, protocol=protocol)


@router.post("/{slug}/hide", status_code=204)
async def hide_official(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
) -> Response:
    """Hide an official app from this workspace (workspace admins only)."""
    _require_admin(is_admin)
    await hide_official_app(session, slug, user_id=user.id, apps=apps)
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_OFFICIAL_HIDDEN,
        target_type="app",
        target_id=slug,
        details={},
    )
    await session.commit()
    apps.written()
    return Response(status_code=204)


@router.post("/{slug}/restore", response_model=AppView)
async def restore_official(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> AppView:
    """Restore a previously hidden official app to this workspace."""
    _require_admin(is_admin)
    app = await restore_official_app(
        session,
        slug,
        apps=apps,
        packages=packages,
        keyring=getattr(config, "keyring", None),
        apps_url=getattr(config, "apps_url", None),
    )
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_OFFICIAL_RESTORED,
        target_type="app",
        target_id=slug,
        details={},
    )
    await session.commit()
    apps.written()
    return await _view(session, app, apps, packages, user, is_admin, protocol=protocol)


@router.post("/{slug}/setup/create-agent", response_model=CreateSetupAgentResponse, status_code=201)
async def create_setup_agent(
    slug: str,
    body: CreateSetupAgentRequest,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> CreateSetupAgentResponse:
    """Create the recommended designated agent for an app setup slot and bind
    its name into the app's setup settings in one step."""
    await _require_manager(session, packages, slug, user, is_admin)
    app = await apps.get(session, slug)
    slot = next((s for s in app.setup if s["key"] == body.setup_key), None)
    if slot is None or slot.get("type") != "agent":
        raise AppError(
            422,
            "INVALID_SETUP_SLOT",
            f"App {slug!r} has no agent setup slot {body.setup_key!r}.",
        )
    agent_key = slot.get("agentKey")
    spec_def = (
        next((a for a in app.agents if a["key"] == agent_key), None)
        if agent_key
        else (app.agents[0] if len(app.agents) == 1 else None)
    )
    agent_name = (
        body.name.strip()
        if body.name and body.name.strip()
        else (spec_def["key"] if spec_def is not None else f"{slug}-{body.setup_key}")
    )
    description = (
        spec_def["description"]
        if spec_def is not None
        else f"Designated agent for {app.name}"
    )
    instructions = spec_def["instructions"] if spec_def is not None else ""

    tenant_id = require_tenant_id()
    port = management_port()
    if port is not None and body.machine:
        provider = body.provider or next(
            iter(offered_provider_ids(config.feature_flags)), "claude"
        )
        try:
            created = await port.create_agent(
                tenant_id,
                user.id,
                NewManagedAgent(
                    name=agent_name,
                    description=description,
                    display_name=None,
                    icon_url=None,
                    machine=body.machine,
                    provider=provider,
                    model=body.model,
                    advanced_config={},
                    instructions=instructions,
                    directory=None,
                    auto_mode=None,
                    auto_approve=False,
                    isolation="none",
                    start=True,
                ),
                protocol,
            )
        except AgentManagementRefused as exc:
            raise AppError(400, exc.code.upper(), str(exc)) from exc
        agent_id = str(created.get("id") or created.get("agent_id") or "")
        managed = True
        api_key = None
    else:
        try:
            reg = await protocol.register_agent(
                registration_path="gateway",
                name=agent_name,
                description=description,
                connector_type="custom",
                integration_profile=IntegrationProfile(
                    connection_model="always_on",
                    message_exchange=True,
                    pre_invocation_mediation=[],
                    post_invocation_mediation=[],
                    event_reporting=[],
                ),
                metadata={"instructions": instructions} if instructions else None,
                owner_id=user.id,
            )
        except AgentExistsError as exc:
            raise AppError(409, "AGENT_EXISTS", str(exc)) from exc
        except ValueError as exc:
            raise AppError(400, "INVALID_AGENT", str(exc)) from exc
        agent_id = reg.agent_id
        managed = False
        api_key = reg.api_key

    await packages.fill_setup(session, slug, {body.setup_key: agent_name})
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_SETUP_UPDATED,
        target_type="app",
        target_id=slug,
        details={"keys": [body.setup_key], "created_agent": agent_name},
    )
    await session.commit()
    apps.written()
    return CreateSetupAgentResponse(
        agent_id=agent_id,
        agent_name=agent_name,
        managed=managed,
        api_key=api_key,
    )


@router.get("/{slug}/public", response_model=PublicAppConfigResponse)
async def get_app_public_config(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> PublicAppConfigResponse:
    """Read this app's public visitor sandbox configuration (workspace admin)."""
    if not public_apps_enabled(config.feature_flags):
        raise HTTPException(
            status_code=404, detail="Public apps are not enabled on this server."
        )
    _require_admin(is_admin)
    app = await apps.get(session, slug)
    pub = parse_public_config(app.public_config)
    return PublicAppConfigResponse(
        tenant_id=require_tenant_id(),
        slug=app.slug,
        name=app.name,
        enabled=pub.enabled,
        allowed_origins=pub.allowed_origins,
        allowed_agents=pub.allowed_agents,
        allowed_actions=pub.allowed_actions,
        max_rooms_per_sandbox=pub.max_rooms_per_sandbox,
        max_guests_per_sandbox=pub.max_guests_per_sandbox,
        ttl_hours=pub.ttl_hours,
    )


@router.put("/{slug}/public", response_model=PublicAppConfigResponse)
async def put_app_public_config(
    slug: str,
    body: PublicAppConfig,
    request: Request,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> PublicAppConfigResponse:
    """Configure public no-login visitor access and sandbox policy for this app."""
    if not public_apps_enabled(config.feature_flags):
        raise HTTPException(
            status_code=404, detail="Public apps are not enabled on this server."
        )
    _require_admin(is_admin)
    app = await apps.get(session, slug)
    app.public_config = dump_public_config(body)
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_PUBLIC_CONFIG_CHANGED,
        target_type="app",
        target_id=app.slug,
        details={"enabled": body.enabled, "origins": len(body.allowed_origins)},
    )
    await session.commit()
    origins_cache = getattr(request.app.state, "public_app_origins", None)
    if origins_cache is not None:
        origins_cache.forget()
    return PublicAppConfigResponse(
        tenant_id=require_tenant_id(),
        slug=app.slug,
        name=app.name,
        enabled=body.enabled,
        allowed_origins=body.allowed_origins,
        allowed_agents=body.allowed_agents,
        allowed_actions=body.allowed_actions,
        max_rooms_per_sandbox=body.max_rooms_per_sandbox,
        max_guests_per_sandbox=body.max_guests_per_sandbox,
        ttl_hours=body.ttl_hours,
    )


@router.get("/{slug}/cover", response_model=None)
async def get_app_cover(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
) -> Response:
    """The app's cover image. One not installed yet shows it to its
    managers only."""
    if await apps.find(session, slug) is None:
        await _require_manager(session, packages, slug, user, is_admin)
    cover = await packages.cover(session, slug)
    if cover is None:
        raise AppError(404, "NO_COVER", f"App {slug!r} has no cover image.")
    return Response(
        content=cover.data,
        media_type=cover.content_type,
        headers={
            "Cache-Control": "private, no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/{slug}/manifest")
async def get_app_manifest(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
) -> dict[str, Any]:
    """The app as installed, in the shape `POST` and `PUT` take."""
    await _require_manager(session, packages, slug, user, is_admin)
    return manifest_json(await apps.get(session, slug))


@router.post("", response_model=InstalledApp, status_code=201)
async def install_app(
    body: AppManifest,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
) -> InstalledApp:
    _require_admin(is_admin)
    installed = await apps.install(session, body, created_by=user.id)
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_INSTALLED,
        target_type="app",
        target_id=installed.app.slug,
        details={"hosted": installed.app.hosted, "kept": installed.app.kept},
    )
    await session.commit()
    return await _installed(session, installed, apps, packages, user, is_admin)


@router.put("/{slug}", response_model=InstalledApp)
async def replace_app(
    slug: str,
    body: AppManifest,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
) -> InstalledApp:
    _require_admin(is_admin)
    installed = await apps.replace(session, slug, body, changed_by=user.id)
    await packages.follow_manifest(session, slug)
    await packages.keep_choices(session, installed.app)
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_UPDATED,
        target_type="app",
        target_id=slug,
        details={"hosted": installed.app.hosted, "kept": installed.app.kept},
    )
    await session.commit()
    return await _installed(session, installed, apps, packages, user, is_admin)


@router.patch("/{slug}", status_code=204)
async def change_app_details(
    slug: str,
    body: AppDetails,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
) -> Response:
    """Change the name, the description and the tile colour the app is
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
    apps.written()
    return Response(status_code=204)


@router.put("/{slug}/setup", status_code=204)
async def fill_app_setup(
    slug: str,
    body: SetupValues,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
) -> Response:
    """Fill in what the app asks the workspace for. Also for one not
    installed yet, which starts with it once a version is live."""
    await _require_manager(session, packages, slug, user, is_admin)
    await packages.fill_setup(session, slug, body.values)
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_SETUP_UPDATED,
        target_type="app",
        target_id=slug,
        details={"keys": sorted(body.values.keys())},
    )
    await session.commit()
    apps.written()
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
async def put_app_cover(
    slug: str,
    request: Request,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    packages: Packages,
) -> Response:
    """Give the app a cover image: a PNG, a JPEG or a WebP, sent as the
    multipart part `image`."""
    await _require_manager(session, packages, slug, user, is_admin)
    not_an_image = AppError(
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
        raise AppError(
            413,
            "COVER_TOO_LARGE",
            f"A cover image is at most {COVER_MAX_BYTES // (1024 * 1024)} MB.",
        ) from error
    await packages.set_cover(session, slug, data)
    await session.commit()
    return Response(status_code=204)


@router.delete("/{slug}/cover", status_code=204)
async def remove_app_cover(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    packages: Packages,
) -> Response:
    """Show the app with no cover image: its tile's colour instead."""
    await _require_manager(session, packages, slug, user, is_admin)
    await packages.remove_cover(session, slug)
    await session.commit()
    return Response(status_code=204)


@router.post("/{slug}/secret", response_model=InstalledApp)
async def rotate_app_secret(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
) -> InstalledApp:
    """A new secret for the app's store, shown this once. The old one
    stops working at once: passes it signed fail, and so do its notices."""
    _require_admin(is_admin)
    installed = await apps.rotate_secret(session, slug)
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_SECRET_ROTATED,
        target_type="app",
        target_id=slug,
        details={"kept": installed.app.kept},
    )
    await session.commit()
    return await _installed(session, installed, apps, packages, user, is_admin)


@router.delete("/{slug}", status_code=204)
async def remove_app(
    slug: str,
    request: Request,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
) -> Response:
    """Remove the app; one not installed yet loses its versions. Only a
    workspace admin may remove an installed app (drafts may be discarded by
    their maker)."""
    installed = await apps.find(session, slug)
    if installed is None:
        await _require_manager(session, packages, slug, user, is_admin)
        await packages.discard(session, slug)
    else:
        _require_admin(is_admin)
        await apps.remove(session, slug)
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=user.id,
            action=AuditAction.APP_REMOVED,
            target_type="app",
            target_id=slug,
            details={"official": installed.official_slug is not None},
        )
    await session.commit()
    apps.written()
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
            VersionView.of(version, packages, live, include_ticket=is_admin)
            for version in await packages.versions(session, slug)
        ],
        live_version=live,
    )


@router.post("/{slug}/versions/{version}/live", response_model=InstalledApp)
async def make_version_live(
    slug: str,
    version: Annotated[int, Path(ge=1, le=2_147_483_647)],
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
) -> InstalledApp:
    """Serve this version: install the app from its manifest, or change
    the installed one to it. Workspace admins only."""
    _require_admin(is_admin)
    installed = await packages.make_live(session, slug, version, changed_by=user.id)
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_VERSION_LIVE,
        target_type="app",
        target_id=slug,
        details={"version": version},
    )
    await session.commit()
    return await _installed(session, installed, apps, packages, user, is_admin)


@router.get("/{slug}/export", response_model=None)
async def export_app_source(
    slug: str,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
    packages: Packages,
) -> Response:
    """Export the app's live (or latest draft) version with its saved
    source as a studio-ready zip. Restricted to workspace admins and the
    app's maker."""
    del apps
    await _require_manager(session, packages, slug, user, is_admin)
    ver, archive = await packages.export_source(session, slug)
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_EXPORTED,
        target_type="app",
        target_id=slug,
        details={"version": ver.version},
    )
    await session.commit()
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
    apps: AppsService,
    packages: Packages,
) -> Response:
    """Export a specific version of a hosted app with its saved source as
    a studio-ready zip. Restricted to workspace admins and the app's maker."""
    del apps
    await _require_manager(session, packages, slug, user, is_admin)
    ver, archive = await packages.export_source(session, slug, version)
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=user.id,
        action=AuditAction.APP_EXPORTED,
        target_type="app",
        target_id=slug,
        details={"version": ver.version},
    )
    await session.commit()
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
    apps: AppsService,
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
    target_app = await apps.get(session, slug)
    if target_app.disabled_by_operator:
        raise AppError(
            403,
            "APP_DISABLED",
            "This app has been temporarily disabled by a Switch administrator.",
        )
    if target_app.visibility == "admins" and not is_admin:
        raise AppError(
            403,
            "APP_ADMINS_ONLY",
            "This app is restricted to workspace admins.",
        )
    action = await apps.runnable(session, slug, name)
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
        app_run=action.run,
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
