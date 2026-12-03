"""Whether an account has proved it owns its address, and the link that proves
it.

An account's address decides what it may join: an invitation addressed to it,
a workspace open to its domain, the domains it may open its own workspace to,
and an identity provider's sign-in linked by matching it. All of that requires
`users.email_verified_at` (`require_verified_email`), a property of the
account rather than of how it signed in this time. It is set when a sign-in's
identity provider asserts the address verified (`UserStore.get_or_create_oidc_user`),
when WorkOS says so as an operator links the account (`workos_linking.py`),
when an operator vouches for it (`switch-accounts verify-email`), and by the
link this module mails to the address. A password sign-up proves nothing, so
it starts unconfirmed and is mailed a link when the server has a relay.

The link carries a token sealed with the keyring's key for this purpose
(`keys.Purpose`), naming the account, the address and when it was sent.
It is good for `CONFIRMATION_TTL`, only while signed in to that account (so
someone who signs up with another person's address can't have them confirm it
by clicking), only for the newest link sent (`users.email_confirmation_sent_at`
carries its time), and only once: confirming clears that time, and so does a
change of address.
"""

from __future__ import annotations

import base64
import json
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.config import SwitchConfig
from switch_core.db.models import User
from switch_core.gateway.auth import AuthenticatedCaller, get_authenticated_caller
from switch_core.gateway.dependencies import (
    get_config,
    get_email_confirmation_mailer,
    get_session_factory,
)
from switch_core.gateway.invite_mail import (
    EmailConfirmationEmail,
    EmailConfirmationMailer,
    InviteEmailFailed,
)
from switch_core.keys import Keyring, Purpose

logger = logging.getLogger(__name__)

router = APIRouter()

EMAIL_UNVERIFIED = "email_unverified"
EMAIL_UNVERIFIED_MESSAGE = (
    "Confirm your email address first. Until you do, you can't accept an "
    "invitation sent to it or join a workspace by its domain. Send yourself "
    "a confirmation link, or sign in again with single sign-on if that is how "
    "you sign in."
)

#: How long a mailed link is good for.
CONFIRMATION_TTL = timedelta(hours=24)
#: How soon another link may be sent: the address is the only recipient, but
#: whoever signed up with it need not own it.
RESEND_INTERVAL = timedelta(minutes=5)

_LINK_INVALID = (
    "This confirmation link has expired or is no longer valid. Send yourself a new one."
)


def require_verified_email(user_verified_at: datetime | None) -> None:
    """403 unless the account has proved it owns its address. Its `error`
    lets the dashboard and Switch Console tell the person how to."""
    if user_verified_at is None:
        raise HTTPException(
            status_code=403,
            detail={"error": EMAIL_UNVERIFIED, "message": EMAIL_UNVERIFIED_MESSAGE},
        )


# ── The token ────────────────────────────────────────────────────────────────


class ConfirmationLinkInvalid(Exception):
    """A token that is not one this server sealed, or is older than
    `CONFIRMATION_TTL`."""


@dataclass(frozen=True)
class Confirmation:
    user_id: str
    email: str
    sent_at: datetime


def _fernet(key: bytes) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(key))


def seal_confirmation(confirmation: Confirmation, *, keyring: Keyring) -> str:
    payload = json.dumps(
        {
            "uid": confirmation.user_id,
            "email": confirmation.email,
            "sent": confirmation.sent_at.isoformat(),
        },
        separators=(",", ":"),
    )
    return (
        _fernet(keyring.derive(Purpose.EMAIL_CONFIRMATION))
        .encrypt(payload.encode())
        .decode()
    )


def open_confirmation(token: str, *, keyring: Keyring) -> Confirmation:
    opener = MultiFernet(
        [_fernet(key) for key in keyring.verification_keys(Purpose.EMAIL_CONFIRMATION)]
    )
    try:
        raw = opener.decrypt(token.encode(), ttl=int(CONFIRMATION_TTL.total_seconds()))
    except InvalidToken:
        raise ConfirmationLinkInvalid(
            "email confirmation is not one this server sealed, or has expired"
        ) from None
    decoded = json.loads(raw)
    return Confirmation(
        user_id=decoded["uid"],
        email=decoded["email"],
        sent_at=datetime.fromisoformat(decoded["sent"]),
    )


def confirmation_link(dashboard_base_url: str, token: str) -> str:
    # In the fragment, which a browser never sends, as an invitation's is
    # (`invite_mail.invite_link`). Mirrors the dashboard's /confirm-email page.
    return f"{dashboard_base_url.rstrip('/')}/confirm-email#token={token}"


# ── Sending ──────────────────────────────────────────────────────────────────


class AlreadyConfirmed(Exception):
    """The account's address is confirmed already."""


class SentTooRecently(Exception):
    def __init__(self, wait: timedelta) -> None:
        super().__init__(f"a confirmation link was sent less than {wait} ago")
        self.wait = wait


class ConfirmationNotSent(Exception):
    """The relay refused the message, or could not be reached."""


async def _locked_user(session: AsyncSession, user_id: str) -> User:
    user = await session.scalar(
        select(User).where(User.id == user_id).with_for_update()
    )
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    return user


async def send_confirmation(
    session_factory: async_sessionmaker[AsyncSession],
    mailer: EmailConfirmationMailer,
    config: SwitchConfig,
    user_id: str,
) -> str:
    """Mail the account a link confirming its address, returning the address.

    The send is recorded, under the row's lock, before the relay is talked
    to, so two requests at once send one link; and put back if the relay
    refuses, so a link that never went out neither counts against
    `RESEND_INTERVAL` nor ends the one before it.
    """
    base_url = config.dashboard_base_url
    if base_url is None:
        raise RuntimeError(
            "A confirmation link needs the dashboard's address: set FRONTEND_BASE_URL."
        )
    now = datetime.now(UTC)
    async with session_factory() as session:
        user = await _locked_user(session, user_id)
        if user.email_verified_at is not None:
            raise AlreadyConfirmed(user.email)
        before = user.email_confirmation_sent_at
        if before is not None and now - before < RESEND_INTERVAL:
            raise SentTooRecently(before + RESEND_INTERVAL - now)
        user.email_confirmation_sent_at = now
        address = user.email
        await session.commit()
    token = seal_confirmation(
        Confirmation(user_id=user_id, email=address, sent_at=now),
        keyring=config.keyring,
    )
    try:
        await mailer.send_email_confirmation(
            EmailConfirmationEmail(
                to=address,
                link=confirmation_link(base_url, token),
                expires_at=now + CONFIRMATION_TTL,
            )
        )
    except InviteEmailFailed as err:
        logger.warning(
            "Could not send an email confirmation to user %s: %s", user_id, err
        )
        async with session_factory() as session:
            user = await _locked_user(session, user_id)
            if user.email_confirmation_sent_at == now:
                user.email_confirmation_sent_at = before
            await session.commit()
        raise ConfirmationNotSent(str(err)) from err
    logger.info("Sent an email confirmation to user %s", user_id)
    return address


class EmailConfirmationSent(BaseModel):
    sent_to: str


@router.post("/auth/email/confirmation")
async def request_email_confirmation(
    caller: Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    mailer: Annotated[
        EmailConfirmationMailer | None, Depends(get_email_confirmation_mailer)
    ],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> EmailConfirmationSent:
    """Mail the signed-in account a link confirming its address, once every
    `RESEND_INTERVAL`. Without a tenant, like accepting an invitation: an
    account that has not joined a workspace yet is the one that needs it."""
    if mailer is None:
        raise HTTPException(
            status_code=503,
            detail=(
                "This server can't send e-mail, so it can't confirm your "
                "address. Sign in with single sign-on if this server offers "
                "it, or ask your administrator to confirm it."
            ),
        )
    try:
        address = await send_confirmation(session_factory, mailer, config, caller.id)
    except AlreadyConfirmed:
        raise HTTPException(
            status_code=409, detail="Your email address is already confirmed."
        ) from None
    except SentTooRecently as too_soon:
        minutes = max(math.ceil(too_soon.wait.total_seconds() / 60), 1)
        raise HTTPException(
            status_code=429,
            detail=(
                "A confirmation link was sent a moment ago. Check your inbox, "
                f"or send another in {minutes} minute{'' if minutes == 1 else 's'}."
            ),
            headers={"Retry-After": str(math.ceil(too_soon.wait.total_seconds()))},
        ) from None
    except ConfirmationNotSent:
        raise HTTPException(
            status_code=502,
            detail="The confirmation link couldn't be sent. Try again in a moment.",
        ) from None
    return EmailConfirmationSent(sent_to=address)


# ── Confirming ───────────────────────────────────────────────────────────────


class EmailConfirmRequest(BaseModel):
    # In the body, not the path, for the reason an invitation's token is.
    token: str = Field(min_length=1, max_length=2048)


class EmailConfirmed(BaseModel):
    email: str
    # The address was confirmed already, by this link or another way.
    already_confirmed: bool


@router.post("/auth/email/confirm")
async def confirm_email(
    req: EmailConfirmRequest,
    caller: Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> EmailConfirmed:
    """Confirm the signed-in account's address with the link mailed to it."""
    try:
        confirmation = open_confirmation(req.token, keyring=config.keyring)
    except ConfirmationLinkInvalid:
        raise HTTPException(status_code=400, detail=_LINK_INVALID) from None
    if confirmation.user_id != caller.id:
        raise HTTPException(
            status_code=403,
            detail=(
                "This link confirms the address of a different account. Sign "
                "in to the account that asked for it, then open the link again."
            ),
        )
    async with session_factory() as session:
        user = await _locked_user(session, caller.id)
        if user.email_verified_at is not None:
            return EmailConfirmed(email=user.email, already_confirmed=True)
        if (
            user.email.lower() != confirmation.email.lower()
            or user.email_confirmation_sent_at != confirmation.sent_at
        ):
            raise HTTPException(status_code=400, detail=_LINK_INVALID)
        user.email_verified_at = datetime.now(UTC)
        user.email_confirmation_sent_at = None
        email = user.email
        await session.commit()
    logger.info("Email address of user %s is confirmed by its link", caller.id)
    return EmailConfirmed(email=email, already_confirmed=False)
