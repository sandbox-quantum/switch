"""Handing an owned thing to another member of the workspace.

One route for every kind, because the rule is the same for all of them: the
current owner or a workspace admin, to a current member of this workspace.
What differs per kind lives in `accounts/transfer.py`.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.accounts.transfer import TransferRefused, transfer_ownership
from switch_core.authz import Principal
from switch_core.chats.service import ChatService
from switch_core.db.models import User, require_tenant_id, room_agents
from switch_core.gateway.auth import get_current_user, get_tenant_is_admin
from switch_core.gateway.chats import get_chat_service
from switch_core.gateway.dependencies import get_session

logger = logging.getLogger(__name__)

router = APIRouter()


class OwnershipTransferRequest(BaseModel):
    kind: str
    id: str
    new_owner_id: str


class OwnershipTransferResponse(BaseModel):
    kind: str
    id: str
    owner_id: str


@router.post("/ownership/transfer")
async def transfer(
    req: OwnershipTransferRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
) -> OwnershipTransferResponse:
    """Make another current member of this workspace the owner of an agent,
    room, package, reference, reference type, library document or template.

    `kind` is one of `agent`, `room`, `package`, `reference`,
    `reference_type`, `document`, `template`; `id` is the thing's id, or the
    slug for a reference type. A refusal is the status and message from
    `TransferRefused`, and changes nothing.
    """
    tenant_id = require_tenant_id()
    try:
        done = await transfer_ownership(
            session,
            tenant_id=tenant_id,
            kind=req.kind,
            resource_id=req.id,
            new_owner_id=req.new_owner_id,
            caller=Principal(user.id, is_admin),
        )
    except TransferRefused as refused:
        await session.rollback()
        raise HTTPException(status_code=refused.status, detail=str(refused)) from None
    rooms: list[str] = []
    if done.kind == "agent":
        rooms = list(
            await session.scalars(
                select(room_agents.c.room_id).where(
                    room_agents.c.agent_id == done.resource_id
                )
            )
        )
    await session.commit()

    # A chat membership held only because its holder owned this agent goes
    # with the ownership.
    await chat_service.sync_rooms(tenant_id, rooms)
    logger.info(
        "%s moved %s %s from %s to %s",
        user.id,
        done.kind,
        done.resource_id,
        done.previous_owner_id,
        done.new_owner_id,
    )
    return OwnershipTransferResponse(
        kind=done.kind,
        id=done.resource_id,
        owner_id=done.new_owner_id,
    )
