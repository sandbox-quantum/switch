"""The dashboard's "Contact support" dialog: what someone writes there is
e-mailed to Switch support (`gateway_support_email`), on Switch Cloud only.

`POST /support/requests` is mounted only on a server with the `switch_cloud`
flag (`gateway/app.py`); anywhere else it does not exist, and the dashboard
links to the documentation instead. It sends through the relay invitations go
through (`gateway/invite_mail.py`), from the server's own address, with the
person's address as Reply-To, so support answers them directly. Without a
relay it answers 503 and names the address to write to.

**Limits.** Each person may send `gateway_support_requests_per_hour` in any
hour, and each workspace `gateway_support_requests_per_day` in any 24 hours,
so the dialog cannot be used to flood the inbox. Each send is a row in
`support_requests` (who, which workspace, when: never what they wrote), and
the limits count those rows. The count and the new row are taken under a
transaction-scoped advisory lock on the workspace, so requests sent in
parallel queue and are counted exactly. The row is committed before the
e-mail goes out, so no lock is held across the relay, and deleted again if the
relay refuses it, or it cannot be built: a message that never went out does
not count. A refusal is 429 with `Retry-After`, saying when the next one may
be sent.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.config import SwitchConfig
from switch_core.db.models import SupportRequest, Tenant, User, require_tenant_id
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.dependencies import (
    get_config,
    get_session,
    get_support_mailer,
)
from switch_core.gateway.invite_mail import (
    InviteEmailFailed,
    SupportMailer,
    SupportRequestEmail,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# A URL path: a slash, then no white space, control character, query or
# fragment.
_PATH = re.compile(r"/[^\s?#\x00-\x1f\x7f]*")

_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)

SUBJECT_MAX_CHARS = 200
MESSAGE_MAX_CHARS = 10_000
PAGE_MAX_CHARS = 2_000


class SupportRequestBody(BaseModel):
    subject: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=SUBJECT_MAX_CHARS
        ),
    ]
    message: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=MESSAGE_MAX_CHARS
        ),
    ]
    # The dashboard page it was sent from, for context: a path, which the
    # browser reports and nothing checks against the dashboard's routes.
    # Anything else (a full URL, a query, white space) is dropped rather than
    # passed on, and the message still goes.
    page: str | None = Field(default=None, max_length=PAGE_MAX_CHARS)

    @field_validator("page")
    @classmethod
    def _path_or_nothing(cls, page: str | None) -> str | None:
        if page is None or _PATH.fullmatch(page) is None:
            return None
        return page


class SupportRequestSent(BaseModel):
    # Where it went, for the dialog to say so.
    sent_to: str


def _in_words(wait: timedelta) -> str:
    minutes = max(math.ceil(wait.total_seconds() / 60), 1)
    if minutes < 60:
        return "1 minute" if minutes == 1 else f"{minutes} minutes"
    hours = math.ceil(minutes / 60)
    return "1 hour" if hours == 1 else f"{hours} hours"


def _wait(
    sent: list[datetime], most: int, window: timedelta, now: datetime
) -> timedelta | None:
    """How long until one more fits, given the times of what was sent within
    `window` (oldest first), or None when one fits now."""
    if len(sent) < most:
        return None
    # The one whose leaving the window brings the count under the limit.
    return sent[len(sent) - most] + window - now


async def _sent_since(
    session: AsyncSession,
    since: datetime,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> list[datetime]:
    query = select(SupportRequest.created_at).where(SupportRequest.created_at > since)
    if tenant_id is not None:
        query = query.where(SupportRequest.tenant_id == tenant_id)
    if user_id is not None:
        query = query.where(SupportRequest.user_id == user_id)
    return list(await session.scalars(query.order_by(SupportRequest.created_at)))


async def _admit(
    session: AsyncSession, config: SwitchConfig, tenant_id: str, user_id: str
) -> str:
    """Count this request against the person's and the workspace's limits and
    record it, or raise 429. Commits; returns the new row's id."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"support_requests:{tenant_id}"},
    )
    now = datetime.now(UTC)
    refusals = []
    mine = await _sent_since(session, now - _HOUR, user_id=user_id)
    wait = _wait(mine, config.gateway_support_requests_per_hour, _HOUR, now)
    if wait is not None:
        refusals.append(
            (
                wait,
                f"You've sent {config.gateway_support_requests_per_hour} messages "
                "to support in the last hour.",
            )
        )
    workspace = await _sent_since(session, now - _DAY, tenant_id=tenant_id)
    wait = _wait(workspace, config.gateway_support_requests_per_day, _DAY, now)
    if wait is not None:
        refusals.append(
            (
                wait,
                "This workspace has sent its daily limit of "
                f"{config.gateway_support_requests_per_day} messages to support.",
            )
        )
    if refusals:
        await session.commit()
        wait, reason = max(refusals, key=lambda refusal: refusal[0])
        wait = max(wait, timedelta(seconds=1))
        logger.info("Refused a support request: %s", reason)
        raise HTTPException(
            status_code=429,
            detail=(
                f"{reason} Try again in {_in_words(wait)}, or write to "
                f"{config.gateway_support_email}."
            ),
            headers={"Retry-After": str(math.ceil(wait.total_seconds()))},
        )
    row = SupportRequest(tenant_id=tenant_id, user_id=user_id, created_at=now)
    session.add(row)
    await session.commit()
    return row.id


@router.post("/support/requests")
async def send_support_request(
    body: SupportRequestBody,
    session: Annotated[AsyncSession, Depends(get_session)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    mailer: Annotated[SupportMailer | None, Depends(get_support_mailer)],
    user: Annotated[User, Depends(get_current_user)],
) -> SupportRequestSent:
    """E-mail what the signed-in person wrote to Switch support, with who
    they are and which workspace they were in, replying to them."""
    if mailer is None:
        raise HTTPException(
            status_code=503,
            detail=(
                "This server can't send e-mail. Write to "
                f"{config.gateway_support_email} instead."
            ),
        )
    tenant_id = require_tenant_id()
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    # Read before `_admit` commits, which expires what the session loaded.
    workspace_name, sender_name, sender_email = tenant.name, user.name, user.email
    request_id = await _admit(session, config, tenant_id, user.id)
    try:
        await mailer.send_support_request(
            SupportRequestEmail(
                to=config.gateway_support_email,
                subject=body.subject,
                message=body.message,
                sender_name=sender_name,
                sender_email=sender_email,
                workspace_name=workspace_name,
                workspace_id=tenant_id,
                page=body.page,
                server=config.dashboard_base_url,
            )
        )
    except Exception as err:
        if isinstance(err, InviteEmailFailed):
            logger.warning("Could not send a support request: %s", err)
        else:
            # Building the message failed (an address the e-mail library
            # will not take, say): not the relay's doing, so worth a trace.
            logger.exception("Could not send a support request")
        # It never went out, so it does not count. Until this commits, a
        # request sent in parallel still counts it and may be refused one
        # short of the limit; the refusal says when to try again, and by then
        # the row is gone.
        await session.execute(
            delete(SupportRequest).where(SupportRequest.id == request_id)
        )
        await session.commit()
        raise HTTPException(
            status_code=502,
            detail=(
                "Your message couldn't be sent. Try again in a moment, or write "
                f"to {config.gateway_support_email}."
            ),
        ) from err
    return SupportRequestSent(sent_to=config.gateway_support_email)
