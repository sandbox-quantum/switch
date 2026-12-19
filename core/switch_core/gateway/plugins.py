"""`/plugins`: the outside services a workspace's rooms keep items in.

A workspace admin registers a plugin with what it says about itself (its
slug, name, address and the types of item it keeps) and is shown, once, the
secret Switch and the plugin share; a new one can be made in its place.
Anyone in the workspace may list its plugins, never their secrets. Removing
a plugin removes every item it keeps from every room. A plugin declared in the
server's configuration (`plugins/declared.py`) is listed with `declared`
true, and can be neither registered, removed nor given a new secret here
(409 `PLUGIN_DECLARED`).

Refusals are answered as `{"detail": {"code", "message"}}`.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.chats.views import CamelModel
from switch_core.db.models import Plugin, User
from switch_core.gateway.auth import get_current_user, get_tenant_is_admin
from switch_core.gateway.dependencies import get_session
from switch_core.plugins.items import RoomItems
from switch_core.plugins.manifest import PluginError

router = APIRouter()


def get_room_items(request: Request) -> RoomItems:
    return request.app.state.room_items  # type: ignore[no-any-return]


async def plugin_error_response(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, PluginError)
    return JSONResponse(
        status_code=exc.status,
        content={"detail": {"code": exc.code, "message": exc.message}},
    )


Items = Annotated[RoomItems, Depends(get_room_items)]
Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]
IsAdmin = Annotated[bool, Depends(get_tenant_is_admin)]


class ItemTypeBody(CamelModel):
    name: str
    instructions: str
    accesses: list[str]


class RegisterRequest(CamelModel):
    slug: str
    name: str
    base_url: str
    item_types: Annotated[list[ItemTypeBody], Field(min_length=1)]


class ItemTypeView(CamelModel):
    name: str
    instructions: str
    accesses: list[str]


class PluginView(CamelModel):
    plugin_id: str
    slug: str
    name: str
    base_url: str
    item_types: list[ItemTypeView]
    # Declared in the server's configuration rather than registered here.
    declared: bool
    created_at: str

    @classmethod
    def of(cls, plugin: Plugin, items: RoomItems) -> PluginView:
        return cls(
            plugin_id=plugin.id,
            slug=plugin.slug,
            name=plugin.name,
            base_url=plugin.base_url,
            item_types=[ItemTypeView(**entry) for entry in plugin.item_types],
            declared=items.is_declared(plugin.slug),
            created_at=plugin.created_at.isoformat(),
        )


class PluginList(CamelModel):
    plugins: list[PluginView]


class RegisteredPlugin(CamelModel):
    plugin: PluginView
    # Shown this once: Switch keeps it encrypted and never shows it again.
    secret: str


def _require_admin(is_admin: bool) -> None:
    if not is_admin:
        raise PluginError(
            403, "NOT_AN_ADMIN", "Only a workspace admin can manage its plugins."
        )


@router.get("", response_model=PluginList)
async def list_plugins(user: CurrentUser, session: Session, items: Items) -> PluginList:
    return PluginList(
        plugins=[PluginView.of(p, items) for p in await items.list_plugins(session)]
    )


@router.post("", response_model=RegisteredPlugin, status_code=201)
async def register_plugin(
    body: RegisterRequest,
    user: CurrentUser,
    is_admin: IsAdmin,
    session: Session,
    items: Items,
) -> RegisteredPlugin:
    _require_admin(is_admin)
    item_types: list[dict[str, Any]] = [t.model_dump() for t in body.item_types]
    plugin, secret = await items.register(
        session,
        slug=body.slug,
        name=body.name,
        base_url=body.base_url,
        item_types=item_types,
        created_by=user.id,
    )
    await session.commit()
    await session.refresh(plugin)
    return RegisteredPlugin(plugin=PluginView.of(plugin, items), secret=secret)


@router.post("/{slug}/secret", response_model=RegisteredPlugin)
async def rotate_plugin_secret(
    slug: str, user: CurrentUser, is_admin: IsAdmin, session: Session, items: Items
) -> RegisteredPlugin:
    """A new secret for the plugin, shown this once. The old one stops
    working at once: passes it signed fail, and so do its notices."""
    _require_admin(is_admin)
    plugin, secret = await items.rotate_secret(session, slug)
    await session.commit()
    await session.refresh(plugin)
    return RegisteredPlugin(plugin=PluginView.of(plugin, items), secret=secret)


@router.delete("/{slug}", status_code=204)
async def remove_plugin(
    slug: str, user: CurrentUser, is_admin: IsAdmin, session: Session, items: Items
) -> Response:
    _require_admin(is_admin)
    await items.remove_plugin(session, slug)
    await session.commit()
    return Response(status_code=204)
