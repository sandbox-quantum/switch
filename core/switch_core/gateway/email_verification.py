"""Whether an account has proved it owns its address, and the link that proves
it.

An account's address decides what it may join: an invitation addressed to it,
a workspace open to its domain, the domains it may open its own workspace to,
and an identity provider's sign-in linked by matching it. On Switch Cloud, all
of that requires `users.email_verified_at` (`require_verified_email`), a
property of the account rather than of how it signed in this time; a server
Switch Console runs, or one its operator runs, takes the address as given. It is set when a sign-in's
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

**Limits.** Whoever signed up with an address need not own it, so sending
links is limited, or the server would be a way to flood someone's inbox.
An account may send one link every `RESEND_INTERVAL` (asking sooner is
answered with the link already sent, not an error), `LINKS_PER_DAY` in any 24
hours, and `MOST_UNANSWERED` in all before an operator has to confirm the
address (`switch-accounts verify-email`); `users.email_confirmations_sent`
holds when each was mailed, and is emptied when the address is confirmed or
changed (`db/email_verification_ddl.py`). The whole server may send
`gateway_email_confirmations_per_day` in 24 hours, counted in
`auth_attempts` so that the count holds across replicas and survives accounts
being confirmed, changed or deleted. A refusal is 429 whose `error` says
which limit (`daily_limit`, `too_many_unanswered`, `server_limit`).
"""

from __future__ import annotations

import base64
import json
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.config import SwitchConfig
from switch_core.db.models import User
from switch_core.db.stores.auth_attempt_store import AuthAttemptStore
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
#: How many links one account may be sent in any 24 hours.
LINKS_PER_DAY = 5
#: How many links one account may be sent, none of them answered, before only
#: an operator can confirm its address.
MOST_UNANSWERED = 10

_DAY = timedelta(days=1)

#: The `auth_attempts` row counting the links the whole server sent in the
#: current 24 hours.
_SERVER_COUNT_KIND = "email_confirmation_server"
_SERVER_COUNT_KEY = "server"

_ATTEMPTS = AuthAttemptStore()

DAILY_LIMIT = "daily_limit"
TOO_MANY_UNANSWERED = "too_many_unanswered"
SERVER_LIMIT = "server_limit"

_LINK_INVALID = (
    "This confirmation link has expired or is no longer valid. Send yourself a new one."
)


def require_verified_email(
    config: SwitchConfig, user_verified_at: datetime | None
) -> None:
    """403 unless the account has proved it owns its address, on Switch Cloud:
    a server that Switch Console runs, or one its operator runs, takes the
    address as given, so its people are not asked for a confirmation it may
    have no relay to send. Its `error` lets the dashboard and Switch Console
    tell the person how to."""
    if config.deployment_kind != "switch_cloud":
        return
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


class ConfirmationRefused(Exception):
    """A limit on sending links holds. `reason` names it; `wait` is how long
    until it lifts, or None when only an operator can lift it."""

    def __init__(self, reason: str, message: str, wait: timedelta | None) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.wait = wait


class ConfirmationNotSent(Exception):
    """The relay refused the message, or could not be reached."""


@dataclass(frozen=True)
class ConfirmationStatus:
    """A link was mailed now (`sent`), or one went out less than
    `RESEND_INTERVAL` ago (`already_sent`). Another may be asked for after
    `retry_after`."""

    status: Literal["sent", "already_sent"]
    email: str
    retry_after: timedelta


async def _locked_user(session: AsyncSession, user_id: str) -> User:
    user = await session.scalar(
        select(User).where(User.id == user_id).with_for_update()
    )
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    return user


def _minutes(wait: timedelta) -> str:
    minutes = max(math.ceil(wait.total_seconds() / 60), 1)
    if minutes < 120:
        return f"{minutes} minute{'' if minutes == 1 else 's'}"
    return f"{math.ceil(minutes / 60)} hours"


def _refuse_for_account(user: User, now: datetime) -> None:
    sent = user.email_confirmations_sent
    if len(sent) >= MOST_UNANSWERED:
        raise ConfirmationRefused(
            TOO_MANY_UNANSWERED,
            f"{MOST_UNANSWERED} confirmation links have been sent to "
            f"{user.email} and none was opened, so no more will be sent. Ask "
            "your administrator to confirm your address, or sign in with "
            "single sign-on if that is how you sign in.",
            None,
        )
    today = sorted(at for at in sent if now - at < _DAY)
    if len(today) >= LINKS_PER_DAY:
        # When the oldest of today's leaves the window, one more may go.
        wait = today[-LINKS_PER_DAY] + _DAY - now
        raise ConfirmationRefused(
            DAILY_LIMIT,
            f"{LINKS_PER_DAY} confirmation links have been sent to {user.email} "
            f"in the last 24 hours. Check your inbox and spam folder, or send "
            f"another in {_minutes(wait)}.",
            wait,
        )


async def _count_for_server(
    session: AsyncSession, config: SwitchConfig, now: datetime
) -> None:
    """Count one link against the server's daily limit, under the row's lock,
    or raise if the limit is reached."""
    [row] = await _ATTEMPTS.lock(
        session, [(_SERVER_COUNT_KIND, _SERVER_COUNT_KEY)], now
    )
    if now - row.window_started_at >= _DAY:
        row.attempts = 0
        row.window_started_at = now
    row.expires_at = row.window_started_at + _DAY
    if row.attempts >= config.gateway_email_confirmations_per_day:
        wait = row.window_started_at + _DAY - now
        logger.warning(
            "Refused an email confirmation: the server has sent its daily "
            "limit of %d (GATEWAY_EMAIL_CONFIRMATIONS_PER_DAY)",
            config.gateway_email_confirmations_per_day,
        )
        raise ConfirmationRefused(
            SERVER_LIMIT,
            "This server has sent as many confirmation links as it may today. "
            f"Try again in {_minutes(wait)}, or ask your administrator to "
            "confirm your address.",
            wait,
        )
    row.attempts += 1


async def _uncount_for_server(session: AsyncSession, now: datetime) -> None:
    [row] = await _ATTEMPTS.lock(
        session, [(_SERVER_COUNT_KIND, _SERVER_COUNT_KEY)], now
    )
    if row.window_started_at <= now and row.attempts > 0:
        row.attempts -= 1


async def send_confirmation(
    session_factory: async_sessionmaker[AsyncSession],
    mailer: EmailConfirmationMailer,
    config: SwitchConfig,
    user_id: str,
) -> ConfirmationStatus:
    """Mail the account a link confirming its address, unless one went out
    less than `RESEND_INTERVAL` ago, or raise `ConfirmationRefused` if a
    limit holds.

    The send is recorded and counted, under the rows' locks (the account's,
    then the server's), before the relay is talked to, so two requests at
    once send one link; and put back if the relay refuses, so a link that
    never went out neither counts against a limit nor ends the one before it.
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
        try:
            _refuse_for_account(user, now)
        except ConfirmationRefused:
            logger.warning(
                "Refused an email confirmation to user %s: a per-account limit holds",
                user_id,
            )
            raise
        before = user.email_confirmation_sent_at
        if before is not None and now - before < RESEND_INTERVAL:
            return ConfirmationStatus(
                status="already_sent",
                email=user.email,
                retry_after=before + RESEND_INTERVAL - now,
            )
        await _count_for_server(session, config, now)
        user.email_confirmation_sent_at = now
        user.email_confirmations_sent = [*user.email_confirmations_sent, now]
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
            user.email_confirmations_sent = [
                at for at in user.email_confirmations_sent if at != now
            ]
            await _uncount_for_server(session, now)
            await session.commit()
        raise ConfirmationNotSent(str(err)) from err
    logger.info("Sent an email confirmation to user %s", user_id)
    return ConfirmationStatus(status="sent", email=address, retry_after=RESEND_INTERVAL)


class EmailConfirmationRequested(BaseModel):
    status: Literal["sent", "already_sent"]
    email: str
    retry_after_seconds: int


def _not_sent_message(config: SwitchConfig) -> str:
    """Why no link went out, and where to turn. Retrying may not help: a relay
    that refuses the address (a mail service in its sandbox, say) refuses it
    every time. Switch Cloud names its support address, as the dashboard's
    Contact Support does; elsewhere whoever runs Switch is the one to ask."""
    turn_to = (
        f"contact {config.gateway_support_email}"
        if config.deployment_kind == "switch_cloud"
        else "ask your administrator"
    )
    return f"We couldn't send the email. Try again later, or {turn_to} if it keeps happening."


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
) -> EmailConfirmationRequested:
    """Mail the signed-in account a link confirming its address, within the
    limits above. Asked again within `RESEND_INTERVAL`, it answers that the
    link already went out. Without a tenant, like accepting an invitation:
    an account that has not joined a workspace yet is the one that needs it."""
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
        outcome = await send_confirmation(session_factory, mailer, config, caller.id)
    except AlreadyConfirmed:
        raise HTTPException(
            status_code=409, detail="Your email address is already confirmed."
        ) from None
    except ConfirmationRefused as refused:
        raise HTTPException(
            status_code=429,
            detail={"error": refused.reason, "message": refused.message},
            headers=(
                None
                if refused.wait is None
                else {"Retry-After": str(math.ceil(refused.wait.total_seconds()))}
            ),
        ) from None
    except ConfirmationNotSent:
        raise HTTPException(status_code=502, detail=_not_sent_message(config)) from None
    return EmailConfirmationRequested(
        status=outcome.status,
        email=outcome.email,
        retry_after_seconds=math.ceil(outcome.retry_after.total_seconds()),
    )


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
