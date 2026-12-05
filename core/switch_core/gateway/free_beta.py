"""Whether the signed-in person has seen the "Free Beta for Switch Cloud"
dialog, which the dashboard and Switch Console each show once. It is kept on
the person, so whichever shows it first, the other does not show it again.
`GET /auth/session` says whether they have (`free_beta_seen`).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import AuthenticatedCaller, get_authenticated_caller
from switch_core.gateway.dependencies import get_system_session, get_user_store

router = APIRouter()


class FreeBetaSeenView(BaseModel):
    free_beta_seen: bool


# Answers someone in no workspace yet, as the license routes do: the dialog
# can be shown before the first one exists. It writes only the person's own
# global `users` row.
@router.put("/auth/me/free-beta-seen")
async def record_free_beta_seen(
    session: Annotated[AsyncSession, Depends(get_system_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    caller: Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)],
) -> FreeBetaSeenView:
    """Record that the signed-in person has seen the Free Beta dialog. The
    first time is kept: asking again changes nothing."""
    user = await user_store.get(session, caller.id)
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    await user_store.record_free_beta_seen(session, user)
    await session.commit()
    return FreeBetaSeenView(free_beta_seen=True)
