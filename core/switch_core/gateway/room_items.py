"""`/chats/{room_id}/items`: the items apps keep in a room, and passes to
them.

Every route requires the caller's membership of the room, as every other
per-room chat route does (`ChatService.require_member`). Being in the room is
also what a pass takes, for read and for write alike: anyone who is in the
room may have a pass for any access the item's type lists. A change to the
room's items reaches its members' chat streams as an `item` frame
(`item.removed` once it is gone).

Refusals are answered as `{"detail": {"code", "message"}}`.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field

from switch_core.apps.item_files import ItemFiles
from switch_core.apps.items import RoomItems
from switch_core.apps.manifest import AppError
from switch_core.apps.views import RoomItemView
from switch_core.chats.views import CamelModel
from switch_core.db.models import require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.gateway.chats import CurrentUser, Service
from switch_core.tenant_context import current_tenant_id


async def _require_workspace_apps_enabled(
    request: Request, _user: CurrentUser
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


def get_room_items(request: Request) -> RoomItems:
    return request.app.state.room_items  # type: ignore[no-any-return]


Items = Annotated[RoomItems, Depends(get_room_items)]


def get_item_files(request: Request) -> ItemFiles:
    return request.app.state.item_files  # type: ignore[no-any-return]


class ItemList(CamelModel):
    items: list[RoomItemView]


class ItemEnvelope(CamelModel):
    item: RoomItemView


class CreateItemRequest(CamelModel):
    app: str
    type: str
    # The app's own id for the item; a new one is made when none is given.
    ref: str | None = None
    title: str
    summary: dict[str, Any] = Field(default_factory=dict)


class PassRequest(CamelModel):
    access: str


class PassResponse(CamelModel):
    # Serialised as `pass`, which Python keeps for itself.
    pass_: str = Field(alias="pass")
    url: str
    expires_at: str


@router.get("/{room_id}/items", response_model=ItemList)
async def list_items(
    room_id: str, user: CurrentUser, service: Service, items: Items
) -> ItemList:
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        room, _ = await service.require_member(session, tenant_id, user, room_id)
        return ItemList(
            items=[
                RoomItemView.of(item, app)
                for item, app in await items.list_items(session, room.id)
            ]
        )


@router.post("/{room_id}/items", response_model=ItemEnvelope)
async def create_item(
    room_id: str,
    body: CreateItemRequest,
    user: CurrentUser,
    service: Service,
    items: Items,
) -> ItemEnvelope:
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        room, _ = await service.require_member(session, tenant_id, user, room_id)
    item, app = await items.create_item(
        tenant_id,
        room,
        app_slug=body.app,
        type_=body.type,
        ref=body.ref,
        title=body.title,
        summary=body.summary,
        created_by=user.id,
    )
    return ItemEnvelope(item=RoomItemView.of(item, app))


@router.delete("/{room_id}/items/{item_id}", status_code=204)
async def delete_item(
    room_id: str,
    item_id: str,
    request: Request,
    user: CurrentUser,
    service: Service,
    items: Items,
) -> Response:
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        room, _ = await service.require_member(session, tenant_id, user, room_id)
    await items.delete_item(tenant_id, room, item_id)
    await get_item_files(request).delete_queued_objects(tenant_id)
    return Response(status_code=204)


@router.post("/{room_id}/items/{item_id}/pass", response_model=PassResponse)
async def item_pass(
    room_id: str,
    item_id: str,
    body: PassRequest,
    user: CurrentUser,
    service: Service,
    items: Items,
) -> PassResponse:
    """A pass to the item for the caller, who is in its room, to hand to the
    app at `url`: its store's address, or, for a app whose items Switch
    keeps, the kept store on the apps address. It lasts five minutes."""
    tenant_id = require_tenant_id()
    async with tenant_session(service.session_factory, tenant_id) as session:
        room, _ = await service.require_member(session, tenant_id, user, room_id)
        item, app = await items.item_in_room(session, room.id, item_id)
    issued = items.issue_pass(
        item, app, access=body.access, subject=user.id, subject_kind="user"
    )
    return PassResponse(
        pass_=issued.token, url=issued.url, expires_at=issued.expires_at.isoformat()
    )
