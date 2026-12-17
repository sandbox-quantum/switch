"""Installing an app by linking Switch as a device of the phone that holds the
account: the third way in, beside OAuth and a claim posted in a chat.

A platform with no bot API (Signal) has no consent screen to redirect to and
no bot to add. What it has is a phone app that links further devices with a
QR code, so Switch becomes one of them: the admin asks for a code, scans it
with the phone, and the daemon that holds the account finishes the link.

An installer that works this way says so (`MessagingAppInstaller.
installs_by_link`). A platform that links devices hands the gateway a
`DeviceLinks` whenever it is offered, with or without the server's own app:
a workspace may link a phone to a daemon of its own on a server that runs
none. The gateway's link routes are generic over the platform and talk only
to this protocol, so another linkable platform implements it and needs no
routes of its own.

Every refusal is an exception carrying what the admin is told, and, where
waiting helps, how long to wait.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

LinkStatus = Literal["waiting_for_scan", "linked", "failed", "expired", "cancelled"]

#: What another link holds: this workspace's pending link, or the daemon's
#: one link at a time.
LinkBusyReason = Literal["workspace", "daemon"]


@dataclass(frozen=True)
class OwnDaemon:
    """A workspace's own daemon, as an own link reaches it."""

    daemon_url: str
    daemon_secret: str | None


@dataclass(frozen=True)
class OwnConnection:
    """A workspace's own connection, linked again on the daemon it already
    uses: the daemon's address and secret are read from the connection, so
    whoever asks never needs the secret."""

    bridge_id: str


#: Where a link runs: None for the server's own app, a workspace's own daemon
#: as entered, or the daemon an own connection already uses.
LinkTarget = OwnDaemon | OwnConnection | None


@dataclass(frozen=True)
class LinkStarted:
    """A link waiting for its code to be scanned: the code as an SVG, and
    when the phone stops accepting it."""

    id: str
    status: LinkStatus
    qr_svg: str
    expires_at: datetime


@dataclass(frozen=True)
class LinkedAccount:
    #: None for an account made without a phone number.
    number: str | None
    aci: str


@dataclass(frozen=True)
class LinkConfirmation:
    """The code the phone sends to confirm the new connection, and whether
    it has."""

    code: str
    confirmed: bool


@dataclass(frozen=True)
class LinkView:
    """Where one link has got to, for the admin waiting on it."""

    id: str
    status: LinkStatus
    expires_at: datetime
    error: str | None
    account: LinkedAccount | None
    bridge_id: str | None
    confirmation: LinkConfirmation | None


class LinkRefusal(RuntimeError):
    """A link could not start, in words for the admin who asked."""


class LinkBusy(LinkRefusal):
    """Another link is under way: this workspace's own, or another on the
    daemon, which links one at a time."""

    def __init__(
        self, message: str, *, reason: LinkBusyReason, retry_after_seconds: int
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds


class LinkRateLimited(LinkRefusal):
    """The workspace started as many links as it may this hour."""

    def __init__(self, message: str, *, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class LinkRefused(LinkRefusal):
    """The daemon, or the address given for it, refused."""


class LinkUnreachable(LinkRefusal):
    """The daemon could not be reached."""


class LinkNotFound(LinkRefusal):
    """No link of that id in this workspace, on this platform; or, starting
    one, no connection of the id given."""


class DeviceLinks(Protocol):
    """One linkable platform's links, as the gateway's routes drive them.

    Each method is for the workspace `tenant_id`, which the route took from
    the caller's own session; none takes another workspace's id from the
    request. An admin check is the route's.
    """

    async def start(
        self, *, tenant_id: str, user_id: str, target: LinkTarget
    ) -> LinkStarted:
        """Ask the daemon `target` names for a code and wait for the phone in
        the background. Raises a `LinkRefusal`.
        """
        ...

    async def read(self, *, tenant_id: str, flow_id: str) -> LinkView:
        """Where a link has got to, from any process. Raises `LinkNotFound`."""
        ...

    async def cancel(self, *, tenant_id: str, flow_id: str) -> None:
        """Stop waiting on a link. One that already ended is left as it is.
        Raises `LinkNotFound`."""
        ...
