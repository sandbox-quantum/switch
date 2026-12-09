"""Where the web dashboard reports what people do in it.

The dashboard has no relay of its own, so it posts its events here, and the
server checks each against the web catalogue (`telemetry/web_catalogue.py`)
and sends it on with its own. An event that is not declared, or carries a
property or value that is not, is refused with a 400: a dashboard sending
one is a bug to see, not something to pass along.

Open to anyone, since the sign-in page reports too. A signed-in caller's
events are reported as that person's. Each browser also sends a random id it
keeps for 30 days (`browser_id`), sent on only as a keyed hash: a signed-out
visitor is one anonymous person by it, and once they sign in their events
carry it beside their account, so what they did before signing in joins
their account. Each
address may post a bounded number of events a minute, so the endpoint cannot
be used to fill analytics with noise. The address is the client's own, as
the sign-in limits read it (`login_limits.counted_address`); every client a
proxy stands for shares one larger allowance instead. Off is a service that
discards, as for every other event, and the dashboard is told not to send
any (`GET /auth/config`).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import OrderedDict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.config import SwitchConfig
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import signed_in_user
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_config,
    get_system_session,
    get_user_store,
)
from switch_core.gateway.login_limits import counted_address
from switch_core.telemetry.attribution import Attribution
from switch_core.telemetry.catalogue import PropertyValue, TelemetryCatalogueError
from switch_core.telemetry.web_catalogue import MAX_EVENTS_PER_POST, validate_web

logger = logging.getLogger(__name__)

router = APIRouter()

# Per address, per minute. A person moving through onboarding sends a few
# dozen; a page left open sends one per page they open.
_EVENTS_PER_MINUTE = 240
# What every client behind a proxy shares, when the proxy's address is all
# the server sees (`login_limits.counted_address`): one process's whole
# dashboard traffic, so a ceiling against a flood rather than a per-person
# allowance.
_SHARED_EVENTS_PER_MINUTE = 20_000
_SHARED = "shared"
_WINDOW_SECONDS = 60.0
# The year 2286 in epoch milliseconds: a visit's start is a time, never a
# number big enough to carry anything else.
_LATEST_SESSION_ID = 10**13
# Addresses remembered at once; the oldest are forgotten first.
_MAX_ADDRESSES = 10_000


class WebEvent(BaseModel):
    name: str = Field(max_length=64)
    properties: dict[str, PropertyValue]


class WebEvents(BaseModel):
    events: list[WebEvent] = Field(max_length=MAX_EVENTS_PER_POST)
    # When the tab's visit began, in epoch milliseconds; left out by a page
    # loaded before it was sent.
    session_id: int | None = Field(default=None, ge=0, le=_LATEST_SESSION_ID)
    # The random id this browser keeps for 30 days; left out by a page loaded
    # before it was sent, or a browser that would not store it. A UUID and
    # nothing else, so nothing a person typed can ride in it.
    browser_id: uuid.UUID | None = None


class _Allowance:
    """How many events each address has posted in its current minute."""

    def __init__(self) -> None:
        self._windows: OrderedDict[str, tuple[float, int]] = OrderedDict()

    def take(self, address: str, count: int, now: float) -> bool:
        limit = _SHARED_EVENTS_PER_MINUTE if address == _SHARED else _EVENTS_PER_MINUTE
        started, used = self._windows.pop(address, (now, 0))
        if now - started >= _WINDOW_SECONDS:
            started, used = now, 0
        if used + count > limit:
            self._windows[address] = (started, used)
            return False
        self._windows[address] = (started, used + count)
        while len(self._windows) > _MAX_ADDRESSES:
            self._windows.popitem(last=False)
        return True


_allowance = _Allowance()


@router.post("/telemetry/events", status_code=204)
async def report_web_events(
    body: WebEvents,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_system_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> Response:
    # Charged before the events are checked, so a flood of refused ones is
    # held back like any other.
    if not _allowance.take(
        counted_address(request) or _SHARED, len(body.events), time.monotonic()
    ):
        raise HTTPException(status_code=429, detail="Too many events; try later.")

    problems: list[str] = []
    for event in body.events:
        try:
            validate_web(event.name, event.properties)
        except TelemetryCatalogueError as exc:
            problems.append(str(exc))
    if problems:
        logger.warning(
            "Refused %d web telemetry events that do not match the catalogue: %s",
            len(problems),
            "; ".join(problems),
        )
        raise HTTPException(status_code=400, detail=problems)

    telemetry = current_telemetry()
    if telemetry is None or not telemetry.enabled or not body.events:
        return Response(status_code=204)

    user = await signed_in_user(request, session, user_store, config)
    await session.commit()
    attribution = Attribution(
        source="web",
        person=None if user is None else user.id,
        browser=None if body.browser_id is None else str(body.browser_id),
    )
    for event in body.events:
        telemetry.emit_web(event.name, attribution, body.session_id, **event.properties)
    return Response(status_code=204)
