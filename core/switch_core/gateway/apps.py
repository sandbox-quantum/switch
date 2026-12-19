"""`/apps`: the apps installed in a workspace, and running their actions.

- `GET /apps` and `GET /apps/{slug}` for anyone in the workspace: each app
  with its actions and the params they take, never their templates.
- `POST /apps`, `PUT /apps/{slug}` and `DELETE /apps/{slug}` for a
  workspace admin, with an app's manifest (`apps/manifest.py`). An app the
  server's configuration installs (`SWITCH_APPS`) is listed with `declared`
  true and can be neither installed again, changed nor removed here
  (409 `APP_DECLARED`).
- `POST /apps/{slug}/actions/{name}` for anyone in the workspace: runs the
  action's template with `params`, as `POST /rooms/from-template-document`
  runs one, and answers the rooms it made as the chat list shows them.

Refusals are answered as `{"detail": {"code", "message"}}`; a template run
refused as `from-template-document` refuses one.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.agent_templates import plan_template
from switch_core.apps.manifest import AppError, AppManifest
from switch_core.apps.service import Apps
from switch_core.apps.templates import action_params
from switch_core.bridges.agent.operations.agent_management import management_port
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.collaboration.models import ChannelInUse
from switch_core.chats.service import ChatService
from switch_core.chats.views import CamelModel, ChatSummary, chat_summaries
from switch_core.config import SwitchConfig
from switch_core.db.models import App, Room, User, require_tenant_id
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
from switch_core.providers.registry import offered_provider_ids
from switch_core.rooms_yaml import RoomReader, RoomYamlService
from switch_core.template_runs import AgentsNotCreated, room_ids_of

router = APIRouter()


def get_apps(request: Request) -> Apps:
    return request.app.state.apps  # type: ignore[no-any-return]


def get_chat_service(request: Request) -> ChatService:
    return request.app.state.chat_service  # type: ignore[no-any-return]


async def app_error_response(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)
    return JSONResponse(
        status_code=exc.status,
        content={"detail": {"code": exc.code, "message": exc.message}},
    )


AppsService = Annotated[Apps, Depends(get_apps)]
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


class AppView(CamelModel):
    slug: str
    name: str
    urls: list[str]
    room_kinds: list[str]
    plugins: list[str]
    settings: dict[str, Any]
    # Installed by the server's configuration rather than by an admin here.
    declared: bool
    actions: list[ActionView]

    @classmethod
    def of(cls, app: App, apps: Apps) -> AppView:
        return cls(
            slug=app.slug,
            name=app.name,
            urls=list(app.urls),
            room_kinds=list(app.room_kinds),
            plugins=list(app.plugins),
            settings=dict(app.settings),
            declared=apps.is_declared(app.slug),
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
        )


class AppList(CamelModel):
    apps: list[AppView]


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


@router.get("", response_model=AppList)
async def list_apps(user: CurrentUser, session: Session, apps: AppsService) -> AppList:
    return AppList(apps=[AppView.of(a, apps) for a in await apps.list_apps(session)])


@router.get("/{slug}", response_model=AppView)
async def get_app(
    slug: str, user: CurrentUser, session: Session, apps: AppsService
) -> AppView:
    return AppView.of(await apps.get(session, slug), apps)


@router.get("/{slug}/manifest")
async def get_app_manifest(
    slug: str, user: CurrentUser, is_admin: IsAdmin, session: Session, apps: AppsService
) -> dict[str, Any]:
    """The app as installed, in the shape `POST` and `PUT` take, for an admin
    to change and send back."""
    _require_admin(is_admin)
    app = await apps.get(session, slug)
    return {
        "slug": app.slug,
        "name": app.name,
        "urls": list(app.urls),
        "roomKinds": list(app.room_kinds),
        "plugins": list(app.plugins),
        "settings": dict(app.settings),
        "actions": list(app.actions),
    }


@router.post("", response_model=AppView, status_code=201)
async def install_app(
    body: AppManifest,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
) -> AppView:
    _require_admin(is_admin)
    app = await apps.install(session, body, created_by=user.id)
    await session.commit()
    apps.written()
    await session.refresh(app)
    return AppView.of(app, apps)


@router.put("/{slug}", response_model=AppView)
async def replace_app(
    slug: str,
    body: AppManifest,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    apps: AppsService,
) -> AppView:
    _require_admin(is_admin)
    app = await apps.replace(session, slug, body, changed_by=user.id)
    await session.commit()
    apps.written()
    await session.refresh(app)
    return AppView.of(app, apps)


@router.delete("/{slug}", status_code=204)
async def remove_app(
    slug: str, user: CurrentUser, is_admin: IsAdmin, session: Session, apps: AppsService
) -> Response:
    _require_admin(is_admin)
    await apps.remove(session, slug)
    await session.commit()
    apps.written()
    return Response(status_code=204)


@router.post("/{slug}/actions/{name}", status_code=201, response_model=None)
async def run_action(
    slug: str,
    name: str,
    body: RunActionRequest,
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
        app=action.run,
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
