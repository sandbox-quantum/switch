"""Telling a box's owner that an image update will stop their box, and
that an update they asked for (`box_update_now`) didn't finish.

A `high` or `low` box image update stops a box that is still awake at its
deadline (`box_updates.py`). Before that, its owner gets an email naming the
workspace and when the box stops, and saying that the next message wakes it
as usual, on the new image. It names no box, image or anything on the box.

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


# ── An owner's own update that didn't finish ────────────────────────────────


class UpdateNowMailer(Protocol):
    async def send_plain_notice(self, *, to: str, subject: str, body: str) -> None: ...


UPDATE_NOW_SUBJECT = "Your cloud device didn't update"
#: Where the person can try again, in both apps.
_WHERE = "You can try again from Settings → Devices."


def update_now_ended_text(
    error: str | None, was_asleep: bool, version: str | None, workspace: str
) -> str:
    """The email's words for an update its owner asked for that didn't
    finish, by its fixed `error`: the same as the device card says, never
    more than is known. `version` is the release it runs, None when Switch
    has no name for it."""
    back_on = version or "its previous version"
    still_on = version or "the same version"
    Device = f"Your cloud device in {workspace}"
    device = f"your cloud device in {workspace}"
    match error:
        case "start_failed":
            line = f"The update didn't finish. {Device} is back on {back_on} and your agents are running. {_WHERE}"
        case "update_failed" if was_asleep:
            line = f"The update didn't finish. Nothing changed: {device} is still on {still_on} and wakes on it next time. {_WHERE}"
        case "update_failed":
            line = f"The update didn't finish. Nothing changed: {device} is still on {still_on}. {_WHERE}"
        case "not_available":
            line = f"The update didn't start. Nothing changed on {device}. {_WHERE}"
        case "stopped":
            line = f"The update stopped because {device} was paused or turned off."
        case "rollback_failed":
            line = f"The update of {device} didn't finish. We've been alerted and are looking at it."
        case "stayed_busy":
            line = f"Your agents stayed busy for 2 hours, so {device} didn't update. {_WHERE}"
        case "newer_testing":
            line = f"A newer version came out while {device} waited, and it's still being tested. You can update once it's ready."
        case _:
            line = f"The update of {device} didn't finish."
    return f"{line}\n\nYou asked for this update in Settings → Devices.\n"


async def notify_update_now_ended(
    session_factory: async_sessionmaker[AsyncSession],
    mailer: UpdateNowMailer | None,
    *,
    owner_id: str,
    tenant_id: str,
    error: str | None,
    was_asleep: bool,
    version: str | None,
) -> None:
    """Email `owner_id` that the update they asked for in `tenant_id` didn't
    finish, in the card's words. Raises `BoxUpdateNoticeFailed` when the
    owner, the workspace or the owner's membership is gone, or the relay
    fails; without a relay, logs that they weren't told."""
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
        to, body = (
            owner.email,
            update_now_ended_text(error, was_asleep, version, workspace.name),
        )
    if mailer is None:
        logger.warning(
            "User %s's update of their cloud device in workspace %s didn't "
            "finish (%s), and they were not told by email: no SMTP relay is "
            "configured (GATEWAY_SMTP_HOST)",
            owner_id,
            tenant_id,
            error,
        )
        return
    try:
        await mailer.send_plain_notice(to=to, subject=UPDATE_NOW_SUBJECT, body=body)
    except Exception as err:
        raise BoxUpdateNoticeFailed(
            f"the update notice to user {owner_id} in workspace {tenant_id} "
            f"was not sent: {err}"
        ) from err
