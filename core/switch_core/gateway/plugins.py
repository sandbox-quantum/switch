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

from switch_core.agent_templates import plan_template
from switch_core.bridges.agent.operations.agent_management import management_port
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.collaboration.models import ChannelInUse
from switch_core.chats.service import ChatService
from switch_core.chats.views import CamelModel, ChatSummary, chat_summaries
from switch_core.config import SwitchConfig
from switch_core.db.models import Plugin, Room, User, require_tenant_id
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
from switch_core.plugins.manifest import PluginError
from switch_core.plugins.service import Installed, Plugins, manifest_json
from switch_core.providers.registry import offered_provider_ids
from switch_core.rooms_yaml import RoomReader, RoomYamlService
from switch_core.template_runs import AgentsNotCreated, room_ids_of

router = APIRouter()


def get_plugins(request: Request) -> Plugins:
    return request.app.state.plugins  # type: ignore[no-any-return]


def get_chat_service(request: Request) -> ChatService:
    return request.app.state.chat_service  # type: ignore[no-any-return]


async def plugin_error_response(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, PluginError)
    return JSONResponse(
        status_code=exc.status,
        content={"detail": {"code": exc.code, "message": exc.message}},
    )


PluginsService = Annotated[Plugins, Depends(get_plugins)]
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

    base_url: str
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
            created_at=plugin.created_at.isoformat(),
        )


class PluginList(CamelModel):
    plugins: list[PluginView]


class InstalledPlugin(CamelModel):
    plugin: PluginView
    # The secret its store shares with Switch where this write made one,
    # shown this once; Switch keeps it encrypted and never shows it again.
    secret: str | None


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
