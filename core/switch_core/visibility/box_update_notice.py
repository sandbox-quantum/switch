"""Telling a box's owner that a critical image update will stop their box.

A critical box image update stops a box that is still awake at its deadline
(`box_updates.py`). Before that, its owner gets an email naming the workspace,
how urgent the update is and when the box stops, and saying that the next
message wakes it as usual, on the new image. It names no box, image or
anything on the box.

The email goes through the relay invitations use (`gateway/invite_mail.py`,
`GATEWAY_SMTP_*`). A deployment without one sends nothing and logs a warning,
and the stop goes ahead all the same. The update sweep calls this once it has
committed, never while it holds a session, because talking to the relay can
take a while.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Tenant, TenantMember, User
from switch_core.db.session_scope import tenant_session
from switch_core.visibility.box_updates import Severity

logger = logging.getLogger(__name__)


class BoxUpdateNoticeFailed(Exception):
    """The owner could not be told: they or the workspace are gone, or the
    relay refused the email."""


@dataclass(frozen=True)
class BoxUpdateEmail:
    to: str
    workspace_name: str
    severity: Severity
    stop_at: datetime


class BoxUpdateMailer(Protocol):
    async def send_box_update(self, email: BoxUpdateEmail) -> None: ...


async def notify_box_update(
    session_factory: async_sessionmaker[AsyncSession],
    mailer: BoxUpdateMailer | None,
    *,
    owner_id: str,
    tenant_id: str,
    severity: Severity,
    stop_at: datetime,
) -> None:
    """Email `owner_id` that their box in `tenant_id` stops at `stop_at` for a
    `severity` update. Raises `BoxUpdateNoticeFailed` when the owner, the
    workspace or the owner's membership of it is gone, or the relay fails."""
    async with tenant_session(session_factory, tenant_id) as session:
        owner = await session.get(User, owner_id)
        workspace = await session.get(Tenant, tenant_id)
        member = await session.scalar(
            select(TenantMember.user_id).where(
                TenantMember.tenant_id == tenant_id,
                TenantMember.user_id == owner_id,
            )
        )
        if owner is None or workspace is None or member is None:
            raise BoxUpdateNoticeFailed(
                f"user {owner_id} is not a member of workspace {tenant_id}"
            )
        email = BoxUpdateEmail(
            to=owner.email,
            workspace_name=workspace.name,
            severity=severity,
            stop_at=stop_at,
        )
    if mailer is None:
        logger.warning(
            "User %s's box in workspace %s stops at %s for a %s update, and "
            "they were not told: no SMTP relay is configured (GATEWAY_SMTP_HOST)",
            owner_id,
            tenant_id,
            stop_at.isoformat(),
            severity,
        )
        return
    try:
        await mailer.send_box_update(email)
    except Exception as err:
        raise BoxUpdateNoticeFailed(
            f"the box update notice to user {owner_id} in workspace {tenant_id} "
            f"was not sent: {err}"
        ) from err
