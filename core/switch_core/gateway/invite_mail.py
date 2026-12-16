"""Sending an invitation to the address it is for, the link that confirms an
account's address (`gateway/email_verification.py`), telling an
organization's admins when one of them stops being one
(`organization_admin_notices.py`), and passing what someone wrote in the
dashboard's Contact support dialog on to support (`gateway/support.py`).

Plain SMTP through the standard library, run off the event loop: any relay
an operator already has (SES SMTP, Postmark, a company relay) works, and
there is no provider SDK to depend on.
"""

from __future__ import annotations

import asyncio
import html
import smtplib
import ssl
from dataclasses import dataclass
from datetime import datetime
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import make_msgid
from typing import TYPE_CHECKING, Protocol

from switch_core.config import SwitchConfig

if TYPE_CHECKING:
    from switch_core.visibility.box_update_notice import BoxUpdateEmail

_SMTP_TIMEOUT_SECONDS = 15


class InviteEmailFailed(Exception):
    """The relay could not be reached or refused the message."""


@dataclass(frozen=True)
class InviteEmail:
    to: str
    link: str
    workspace_name: str
    inviter_name: str
    role: str
    expires_at: datetime


@dataclass(frozen=True)
class AdminChangeEmail:
    """A change to who administers an organization, for one recipient:
    `summary` says who did what to whom in which organization, `reason` is
    the platform operator's when one gave it."""

    to: str
    subject: str
    summary: str
    occurred_at: datetime
    reason: str | None
    # None for the person it was made to, while they are no organization
    # admin there, who can't open the log.
    audit_log_link: str | None


@dataclass(frozen=True)
class SupportRequestEmail:
    """What someone wrote to support from the dashboard (`gateway/support.py`),
    with who they are and where they were, for the team to reply to."""

    to: str
    subject: str
    message: str
    sender_name: str
    sender_email: str
    workspace_name: str
    workspace_id: str
    # The dashboard page they were on, as the browser reported it.
    page: str | None
    # The dashboard this server serves, when it knows it.
    server: str | None


@dataclass(frozen=True)
class EmailConfirmationEmail:
    """The link that confirms an account's address, mailed to that address
    (`gateway/email_verification.py`)."""

    to: str
    link: str
    expires_at: datetime


@dataclass(frozen=True)
class LinkJoinEmail:
    """Someone joined an organization through one of its invite links, for
    one of its admins (`organization_invite_link_notices.py`)."""

    to: str
    organization_name: str
    joiner: str
    maker: str
    uses_remaining: int
    users_link: str


class LinkJoinMailer(Protocol):
    async def send_link_join(self, email: LinkJoinEmail) -> None: ...


class EmailConfirmationMailer(Protocol):
    async def send_email_confirmation(self, email: EmailConfirmationEmail) -> None: ...


class SupportMailer(Protocol):
    async def send_support_request(self, email: SupportRequestEmail) -> None: ...


class PlainNoticeMailer(Protocol):
    async def send_plain_notice(self, *, to: str, subject: str, body: str) -> None: ...


class InviteMailer(Protocol):
    async def send_invitation(self, invite: InviteEmail) -> None: ...

    async def send_admin_change(self, email: AdminChangeEmail) -> None: ...


def invite_link(frontend_base_url: str, token: str) -> str:
    # In the fragment, which a browser never sends: the token is a bearer
    # credential and stays out of every server and proxy log on the way.
    # Mirrors `inviteUrl` in gateway/src/data/sessionState.ts.
    return f"{frontend_base_url.rstrip('/')}/invite#token={token}"


def _one_line(value: str) -> str:
    # A header may not carry a line break, and names are user-supplied.
    return " ".join(value.split())


def build_invite_message(invite: InviteEmail, sender: str) -> EmailMessage:
    expires = invite.expires_at.strftime("%Y-%m-%d %H:%M UTC")
    message = EmailMessage()
    message["Subject"] = (
        f"{_one_line(invite.inviter_name)} invited you to "
        f"{_one_line(invite.workspace_name)} on Switch"
    )
    message["From"] = sender
    message["To"] = invite.to
    message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or None)
    message.set_content(
        f"{invite.inviter_name} invited you to join the {invite.workspace_name} "
        f"workspace on Switch as {invite.role}.\n"
        "\n"
        f"Accept the invitation:\n{invite.link}\n"
        "\n"
        f"Sign in with {invite.to} — the invitation is for that address and "
        "cannot be accepted from another account.\n"
        f"It expires {expires}.\n"
        "\n"
        "If you weren't expecting this, you can ignore it.\n"
    )
    e = html.escape
    message.add_alternative(
        "<!doctype html><html><body>"
        f"<p>{e(invite.inviter_name)} invited you to join the "
        f"<strong>{e(invite.workspace_name)}</strong> workspace on Switch as "
        f"{e(invite.role)}.</p>"
        f'<p><a href="{e(invite.link)}">Accept the invitation</a></p>'
        f"<p>Sign in with {e(invite.to)} — the invitation is for that address "
        "and cannot be accepted from another account. "
        f"It expires {e(expires)}.</p>"
        "<p>If you weren't expecting this, you can ignore it.</p>"
        "</body></html>",
        subtype="html",
    )
    return message


def build_email_confirmation_message(
    email: EmailConfirmationEmail, sender: str
) -> EmailMessage:
    expires = email.expires_at.strftime("%Y-%m-%d %H:%M UTC")
    message = EmailMessage()
    message["Subject"] = "Confirm your email address for Switch"
    message["From"] = sender
    message["To"] = email.to
    message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or None)
    message.set_content(
        f"Someone signed up for Switch with {email.to}. If it was you, confirm "
        "the address:\n"
        f"{email.link}\n"
        "\n"
        "Open it while signed in to that account. Until the address is "
        "confirmed, the account can't accept invitations sent to it or join "
        "workspaces open to its domain.\n"
        f"The link expires {expires}.\n"
        "\n"
        "If it wasn't you, ignore this e-mail and nothing is confirmed.\n"
    )
    e = html.escape
    message.add_alternative(
        "<!doctype html><html><body>"
        f"<p>Someone signed up for Switch with {e(email.to)}. If it was you, "
        "confirm the address:</p>"
        f'<p><a href="{e(email.link)}">Confirm your email address</a></p>'
        "<p>Open it while signed in to that account. Until the address is "
        "confirmed, the account can't accept invitations sent to it or join "
        "workspaces open to its domain. "
        f"The link expires {e(expires)}.</p>"
        "<p>If it wasn't you, ignore this e-mail and nothing is confirmed.</p>"
        "</body></html>",
        subtype="html",
    )
    return message


def build_link_join_message(email: LinkJoinEmail, sender: str) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = (
        f"{_one_line(email.joiner)} joined {_one_line(email.organization_name)} "
        "with an invite link"
    )
    message["From"] = sender
    message["To"] = email.to
    message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or None)
    uses = "1 use" if email.uses_remaining == 1 else f"{email.uses_remaining} uses"
    message.set_content(
        f"{email.joiner} joined {email.organization_name} as a Member, with an "
        f"invite link {email.maker} made. The link has {uses} left.\n"
        "\n"
        "If they shouldn't be there, remove them, or revoke the link, in "
        f"Organization settings > Users:\n{email.users_link}\n"
        "\n"
        "You're receiving this because you are an organization admin there.\n"
    )
    e = html.escape
    message.add_alternative(
        "<!doctype html><html><body>"
        f"<p>{e(email.joiner)} joined <strong>{e(email.organization_name)}"
        f"</strong> as a Member, with an invite link {e(email.maker)} made. "
        f"The link has {e(uses)} left.</p>"
        "<p>If they shouldn't be there, remove them, or revoke the link, in "
        f'<a href="{e(email.users_link)}">Organization settings &rsaquo; Users</a>.</p>'
        "<p>You're receiving this because you are an organization admin there.</p>"
        "</body></html>",
        subtype="html",
    )
    return message


def build_admin_change_message(email: AdminChangeEmail, sender: str) -> EmailMessage:
    when = email.occurred_at.strftime("%Y-%m-%d %H:%M UTC")
    message = EmailMessage()
    message["Subject"] = _one_line(email.subject)
    message["From"] = sender
    message["To"] = email.to
    message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or None)
    reason = "" if email.reason is None else f"\nThe reason given: {email.reason}\n"
    audit_log = (
        "The organization's audit log records it.\n"
        if email.audit_log_link is None
        else f"The organization's audit log records it:\n{email.audit_log_link}\n"
    )
    message.set_content(
        f"{email.summary}\n"
        f"{reason}"
        "\n"
        f"When: {when}\n"
        "\n"
        f"{audit_log}"
        "\n"
        "You're receiving this because you are an organization admin there, or "
        "because the change was to you.\n"
    )
    e = html.escape
    reason_html = (
        "" if email.reason is None else f"<p>The reason given: {e(email.reason)}</p>"
    )
    audit_log_html = (
        "<p>The organization's audit log records it.</p>"
        if email.audit_log_link is None
        else f'<p><a href="{e(email.audit_log_link)}">Open the organization\'s audit '
        "log</a></p>"
    )
    message.add_alternative(
        "<!doctype html><html><body>"
        f"<p>{e(email.summary)}</p>"
        f"{reason_html}"
        f"<p>When: {e(when)}</p>"
        f"{audit_log_html}"
        "<p>You're receiving this because you are an organization admin there, "
        "or because the change was to you.</p>"
        "</body></html>",
        subtype="html",
    )
    return message


def build_support_request_message(
    email: SupportRequestEmail, sender: str
) -> EmailMessage:
    """Plain text only: everything in it but the context lines is what a
    person typed, and support reads it as typed."""
    message = EmailMessage()
    message["Subject"] = f"[Switch support] {_one_line(email.subject)}"
    message["From"] = sender
    message["To"] = email.to
    # Replying answers the person, never the relay's address.
    message["Reply-To"] = Address(
        display_name=_one_line(email.sender_name), addr_spec=email.sender_email
    )
    message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or None)
    context = [
        f"From: {_one_line(email.sender_name)} <{email.sender_email}>",
        f"Workspace: {_one_line(email.workspace_name)} ({email.workspace_id})",
    ]
    if email.page:
        context.append(f"Page: {_one_line(email.page)}")
    if email.server:
        context.append(f"Server: {email.server}")
    message.set_content(
        f"{email.message.rstrip()}\n"
        "\n"
        "--\n"
        "Sent from the Switch dashboard's Contact support dialog.\n"
        + "\n".join(context)
        + "\n"
    )
    return message


def build_box_update_message(email: BoxUpdateEmail, sender: str) -> EmailMessage:
    when = email.stop_at.strftime("%Y-%m-%d %H:%M UTC")
    workspace = _one_line(email.workspace_name)
    message = EmailMessage()
    message["Subject"] = f"Your Switch cloud machine in {workspace} restarts at {when}"
    message["From"] = sender
    message["To"] = email.to
    message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or None)
    urgent = (
        f"This is an urgent update: replies still running at {when} will be stopped then.\n\n"
        if email.severity == "critical"
        else ""
    )
    message.set_content(
        f"Your Switch cloud machine in the {workspace} workspace needs an "
        f"update, and will stop at {when} to take it.\n"
        "\n"
        f"{urgent}"
        "Your agents' files are kept. The next message to one of them starts the "
        "machine again, on the updated version, as it does after it falls asleep.\n"
        "\n"
        "It takes the update sooner on its own once its agents have been idle "
        "for a few minutes.\n"
    )
    e = html.escape
    message.add_alternative(
        "<!doctype html><html><body>"
        f"<p>Your Switch cloud machine in the <strong>{e(workspace)}</strong> "
        f"workspace needs an update, and will stop at {e(when)} to take it.</p>"
        + (
            f"<p>This is an urgent update: replies still running at {e(when)} will be "
            "stopped then.</p>"
            if email.severity == "critical"
            else ""
        )
        + "<p>Your agents' files are kept. The next message to one of them starts "
        "the machine again, on the updated version, as it does after it falls "
        "asleep.</p>"
        "<p>It takes the update sooner on its own once its agents have been "
        "idle for a few minutes.</p>"
        "</body></html>",
        subtype="html",
    )
    return message


class SmtpInviteMailer:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        tls: str,
        username: str | None,
        password: str | None,
        sender: str,
    ) -> None:
        self._host = host
        self._port = port
        self._tls = tls
        self._username = username
        self._password = password
        self._sender = sender

    @classmethod
    def from_config(cls, config: SwitchConfig) -> SmtpInviteMailer:
        if not config.gateway_smtp_host or not config.gateway_smtp_from:
            raise ValueError("SMTP is not configured")
        return cls(
            host=config.gateway_smtp_host,
            port=config.gateway_smtp_port,
            tls=config.gateway_smtp_tls,
            username=config.gateway_smtp_username,
            password=config.gateway_smtp_password,
            sender=config.gateway_smtp_from,
        )

    async def send_invitation(self, invite: InviteEmail) -> None:
        await self._deliver(build_invite_message(invite, self._sender))

    async def send_admin_change(self, email: AdminChangeEmail) -> None:
        await self._deliver(build_admin_change_message(email, self._sender))

    async def send_link_join(self, email: LinkJoinEmail) -> None:
        await self._deliver(build_link_join_message(email, self._sender))

    async def send_box_update(self, email: BoxUpdateEmail) -> None:
        await self._deliver(build_box_update_message(email, self._sender))

    async def send_support_request(self, email: SupportRequestEmail) -> None:
        await self._deliver(build_support_request_message(email, self._sender))

    async def send_email_confirmation(self, email: EmailConfirmationEmail) -> None:
        await self._deliver(build_email_confirmation_message(email, self._sender))

    async def send_plain_notice(self, *, to: str, subject: str, body: str) -> None:
        message = EmailMessage()
        message["From"] = self._sender
        message["To"] = _one_line(to)
        message["Subject"] = _one_line(subject)
        message.set_content(body)
        await self._deliver(message)

    async def _deliver(self, message: EmailMessage) -> None:
        try:
            await asyncio.to_thread(self._send, message)
        except (smtplib.SMTPException, OSError) as err:
            raise InviteEmailFailed(
                f"sending via {self._host}:{self._port} failed: {err}"
            ) from err

    def _send(self, message: EmailMessage) -> None:
        context = ssl.create_default_context()
        smtp: smtplib.SMTP
        if self._tls == "tls":
            smtp = smtplib.SMTP_SSL(
                self._host,
                self._port,
                timeout=_SMTP_TIMEOUT_SECONDS,
                context=context,
            )
        else:
            smtp = smtplib.SMTP(self._host, self._port, timeout=_SMTP_TIMEOUT_SECONDS)
        with smtp:
            if self._tls == "starttls":
                smtp.starttls(context=context)
            if self._username and self._password:
                smtp.login(self._username, self._password)
            smtp.send_message(message)
